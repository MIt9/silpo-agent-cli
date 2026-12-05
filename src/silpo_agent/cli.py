"""silpo-agent CLI entrypoint. `reorder` wires the pipeline together per the
PRD's module order: Address Resolver -> Cart Context Resolver -> Order
Aggregator -> Substitution Resolver -> (optional) Promo Optimizer -> Cart
Writer -> report. Cart Context Resolver resolves branchId/companyId/
deliveryType/timeslot/products/bonus_available/raw timeslot-address-shipments
(see cart_context.py); its `CartContext` is threaded through to Substitution
Resolver (issue #18, for its availability/replacement lookups), Promo
Optimizer (issue #20, for its bonus-application `silpo_update_shopping_cart`
call), and Cart Writer (issue #19, as the source of truth for the
non-empty-cart guard and the branch/company fallback on each add-to-cart
item). Cart Writer owns the non-empty cart guard (warn-and-proceed-or-abort)
and the optional `--budget` trim; the CLI only parses `--budget` and reports
the outcome. Promo Optimizer runs only when `--optimize promos` is passed --
the module isn't even called otherwise, so a plain `reorder` makes zero
promo-related MCP calls (CONTEXT.md's "Promo optimization" entry).
"""

import argparse
import sys
from datetime import date
from importlib.metadata import version

from silpo_agent.address_resolver import resolve_address
from silpo_agent.auth import AuthError, MCPClient, MCPError, TokenStore
from silpo_agent.update import update_cli

from silpo_agent.cart_context import (
    confirm_no_blocking_validations,
    errors_are_only_stale_timeslot,
    resolve_cart_context,
)
from silpo_agent.cart_editor import (
    add_cart_item,
    CartEditError,
    clear_cart,
    remove_cart_item,
    resolve_product_by_slug,
    search_replacement_candidates,
    set_cart_item_quantity,
    swap_cart_item,
)
from silpo_agent.cart_viewer import format_cart
from silpo_agent.cart_writer import trim_by_source_priority, write_cart
from silpo_agent.coupons_lister import list_coupons
from silpo_agent.delivery_settings import roll_timeslot_to_nearest, run_delivery_settings
from silpo_agent.favorites import FavoriteError, add_favorite, list_favorites, remove_favorite
from silpo_agent.favorites_deals import fetch_favorite_products, list_favorites_deals
from silpo_agent.log_store import ReorderLogStore
from silpo_agent.loyalty import get_loyalty_summary
from silpo_agent.norm_dataset import get_norms
from silpo_agent.norm_top_up import find_uncovered_categories, resolve_norm_top_up_items
from silpo_agent.order_aggregator import InsufficientOrderHistoryError, TypicalItem, derive_typical_items
from silpo_agent.order_history import run_orders
from silpo_agent.product_search import run_search
from silpo_agent.promo_finder import find_promo_alternatives
from silpo_agent.promo_optimizer import optimize_promos
from silpo_agent.promo_scanner import CategoryNotFoundError, list_category_titles, resolve_category, scan_deals
from silpo_agent.substitution_resolver import SubstitutionResult, resolve_substitutions
from silpo_agent.timeslot_format import format_timeslot


class NonInteractivePromptError(Exception):
    """Raised by `_auto_yes_input_fn` when `--yes` hits a prompt it can't
    safely auto-answer -- a free-text question (`"Enter a delivery
    address: "`, NovaPoshta's settlement search). Returning "y" there would
    send garbage as a real API query. Caught at the `_run_*` boundary in
    `main`, which prints the offending prompt to stderr and exits 1."""


def _auto_yes_input_fn(print_fn):
    """input_fn for `--yes` runs with no terminal attached.

    Only answers the two prompt shapes it actually understands:
    - yes/no (`[y/N]` / `[Y/n]` in the text) -> "y"
    - numbered pick (ends with "number:", or the address resolver's
      "Pick a number, or type a new address: ") -> "1"
    Anything else is a free-text prompt -- it raises
    `NonInteractivePromptError` rather than feeding "y" into a search call.
    So `--yes` supports DeliveryHome/SelfPickup (numbered picks) but not
    NovaPoshta or a brand-new address (free-text). Every answer is echoed
    via print_fn so `--yes` runs stay auditable.
    """

    def _input(prompt: str) -> str:
        low = prompt.lower()
        if "[y/n]" in low:
            answer = "y"
        elif prompt.rstrip().endswith("number:") or "a number," in prompt:
            answer = "1"
        else:
            raise NonInteractivePromptError(prompt.strip())
        print_fn(f"{prompt}{answer}")
        return answer

    return _input


def _report_unanswerable_prompt(exc: NonInteractivePromptError) -> int:
    print(f"--yes: cannot auto-answer prompt: {exc}", file=sys.stderr)
    return 1


def _format_mcp_error(exc: MCPError) -> str:
    """An MCP error payload is usually a dict (`code`/`message`), not a
    sentence -- pull the human part out instead of printing the raw dict."""
    err = exc.args[0] if exc.args else exc
    if isinstance(err, dict):
        return str(err.get("message") or err.get("error_description") or err)
    return str(err)


def _report_auth_error(exc: AuthError) -> int:
    print(f"Error: authentication failed: {exc}", file=sys.stderr)
    print(
        "If the browser login didn't complete, run the command again; "
        "to reset the cached login, run 'silpo-agent clear-context --yes'.",
        file=sys.stderr,
    )
    return 1


def _report_mcp_error(exc: MCPError) -> int:
    print(f"Error: Silpo request failed: {_format_mcp_error(exc)}", file=sys.stderr)
    return 1


def _silence_broken_pipe() -> None:
    """Piped into `head` (or a closed terminal), stdout's fd is gone --
    point it at devnull so interpreter shutdown doesn't print its own
    `BrokenPipeError: Exception ignored` after we already exited cleanly."""
    try:
        import os

        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
    except OSError:
        pass


def _maybe_roll_stale_timeslot(client, cart_context, *, resolved_address, log_store, input_fn, print_fn):
    """Shared by `reorder` and `smart-cart`, run right before the
    `confirm_no_blocking_validations` gate: if a stale/expired timeslot
    (`timeslot.not_found`) is the *only* blocking validation, offer to roll
    it to the nearest available slot -- interactive one-line confirm
    (default yes), or automatic under `--yes` (routed through `input_fn`,
    which answers "y" to the `[Y/n]` prompt). On a successful roll the cart
    context is re-resolved so product search/substitution run against the
    fresh context. Any non-timeslot error, a decline, or a failed roll
    returns `cart_context` untouched, so the existing gate then handles it
    exactly as before."""
    if not errors_are_only_stale_timeslot(cart_context):
        return cart_context
    answer = (input_fn or input)("Stale timeslot -- use nearest available? [Y/n] ").strip().lower()
    if answer not in ("", "y", "yes"):
        return cart_context
    if not roll_timeslot_to_nearest(client, cart_context, print_fn=print_fn).applied:
        return cart_context
    return resolve_cart_context(
        client, resolved_address=resolved_address, log_store=log_store, input_fn=input_fn, print_fn=print_fn
    )


def _run_reorder(
    last: int,
    threshold: float,
    client,
    log_store,
    budget: float | None = None,
    optimize: str | None = None,
    yes: bool = False,
    print_fn=None,
) -> int:
    print_fn = print_fn or print
    input_fn = _auto_yes_input_fn(print_fn) if yes else None

    address = resolve_address(client, log_store, input_fn=input_fn, print_fn=print_fn)
    if address is None:
        print("reorder: no delivery address resolved; aborting before product search", file=sys.stderr)
        return 1

    # Pass the already-resolved address through so Cart Context Resolver's
    # no-shipments fallback (issue #29) reuses it instead of prompting again.
    cart_context = resolve_cart_context(
        client, resolved_address=address, log_store=log_store, input_fn=input_fn, print_fn=print_fn
    )

    if address:
        print_fn(f"Delivering to: {address.label}")
    if cart_context.delivery_type:
        print_fn(f"Delivery type: {cart_context.delivery_type}")
    if cart_context.timeslot_start:
        print_fn(f"Timeslot: {format_timeslot(cart_context.timeslot_start, cart_context.timeslot_end)}")
    else:
        print_fn("Timeslot: not set yet -- run 'silpo-agent delivery' to choose one")

    cart_context = _maybe_roll_stale_timeslot(
        client, cart_context, resolved_address=address, log_store=log_store, input_fn=input_fn, print_fn=print_fn
    )

    if not confirm_no_blocking_validations(cart_context, input_fn=input_fn, print_fn=print_fn):
        print_fn("Aborted: fix the delivery context (e.g. run 'silpo-agent delivery') and try again.")
        return 1

    orders_response = client.call("silpo_get_my_online_orders", {"limit": min(last, 100)}) or []
    orders = orders_response.get("orders", []) if isinstance(orders_response, dict) else orders_response
    try:
        typical_items = derive_typical_items(orders, last=last, threshold=threshold)
    except InsufficientOrderHistoryError as exc:
        print(f"reorder: {exc}", file=sys.stderr)
        return 1

    substitution_result = resolve_substitutions(
        client, log_store, typical_items, cart_context, input_fn=input_fn, print_fn=print_fn
    )

    items = substitution_result.items
    promo_result = None
    if optimize == "promos":
        promo_result = optimize_promos(client, items, cart_context)
        items = promo_result.items

    report = write_cart(client, items, cart_context, budget=budget, input_fn=input_fn, print_fn=print_fn)

    for original_id, replacement_id in substitution_result.substitutions:
        print(f"Substituted {original_id} -> {replacement_id}")
    if substitution_result.unavailable:
        print(f"Unavailable ({len(substitution_result.unavailable)}): {', '.join(substitution_result.unavailable)}")
    if promo_result is not None and promo_result.bonus_applied:
        print(f"Applied {promo_result.bonus_applied:.2f} bonus points to cart")

    if report.aborted:
        return 1

    if report.trimmed:
        print(f"Trimmed {len(report.trimmed)} item(s) to fit budget {budget:.2f}:")
        for product_id, price in report.trimmed:
            print(f"  - {product_id}: {price:.2f}")
    print(f"Added {len(report.items_added)} item(s):")
    for product_id, price in report.items_added:
        print(f"  - {product_id}: {price:.2f}")
    print(f"Total: {report.total:.2f}")
    print("Check your cart: https://silpo.ua/basket")
    return 0


def _current_month() -> int:
    """The one place `_run_smart_cart` reads the real clock (ticket 06) --
    `norm_dataset.get_norms`/`norm_top_up.resolve_norm_top_up_items` stay
    pure and take `month` as an explicit argument instead."""
    return date.today().month


def _run_smart_cart(
    last: int | None,
    threshold: float | None,
    client,
    log_store,
    yes: bool = False,
    print_fn=None,
    people: int = 1,
    basket_type: str = "eco",
    budget: float | None = None,
    fill_to: float | None = None,
    no_reorder: bool = False,
) -> int:
    """Ticket 02/04/05: same pipeline as `_run_reorder` (Address Resolver ->
    Cart Context Resolver -> Order Aggregator -> Substitution Resolver ->
    Cart Writer), plus two extra stages layered on top of the typical
    items, in order: discounted favorites (Favorites Deals, ticket 02,
    deduplicated by product id), then a norm top-up (ticket 04) -- for any
    norm-dataset category with no real product-id overlap with what's
    already going into the cart, the top search result for that norm's
    product name is proposed (at `quantity_per_person * people`, rounded to
    a valid step) and shown as its own list with a single [y/N] gate before
    being folded into the one `write_cart` call. Declining adds nothing
    from norms; typical items and favorites-deals are unaffected either
    way.

    Ticket 05: if --budget is set and the combined total would exceed it,
    `cart_writer.trim_by_source_priority` trims norm items first (they're
    guesses, not known purchases), then favorites-deals, then typical items
    as the last resort -- deliberately NOT the single merged-list `budget=`
    path `write_cart` offers (that trims by frequency across the whole
    list at once, which would mis-order norms/favorites since both are
    built with frequency=0.0). The already-trimmed list is passed to
    `write_cart` with `budget=None` since the trim already happened.

    `--fill-to` is the opposite of `--budget` (and mutually exclusive with
    it): instead of trimming down to a cap, it tops the cart UP toward a
    target spend. After the typical/favorite/norm sources settle, store-wide
    deals (`promo_scanner.scan_deals`, discount-% desc) are walked and any
    that still fit under the target -- and aren't already in the cart or a
    pending add -- are proposed behind a single [y/N] gate, then folded into
    the same `write_cart` call as another source."""
    print_fn = print_fn or print
    input_fn = _auto_yes_input_fn(print_fn) if yes else None

    if people <= 0:
        print_fn(f"smart-cart: --people must be a positive integer, got {people}")
        return 1

    if fill_to is not None and budget is not None:
        print_fn("smart-cart: --fill-to and --budget are mutually exclusive")
        return 1

    if fill_to is not None and fill_to <= 0:
        print_fn(f"smart-cart: --fill-to must be a positive number, got {fill_to}")
        return 1

    if not no_reorder and (last is None or threshold is None):
        print_fn("smart-cart: --last/--threshold are required unless --no-reorder is set")
        return 1

    address = resolve_address(client, log_store, input_fn=input_fn, print_fn=print_fn)
    if address is None:
        print("smart-cart: no delivery address resolved; aborting before product search", file=sys.stderr)
        return 1

    cart_context = resolve_cart_context(
        client, resolved_address=address, log_store=log_store, input_fn=input_fn, print_fn=print_fn
    )

    if address:
        print_fn(f"Delivering to: {address.label}")
    if cart_context.delivery_type:
        print_fn(f"Delivery type: {cart_context.delivery_type}")
    if cart_context.timeslot_start:
        print_fn(f"Timeslot: {format_timeslot(cart_context.timeslot_start, cart_context.timeslot_end)}")
    else:
        print_fn("Timeslot: not set yet -- run 'silpo-agent delivery' to choose one")

    cart_context = _maybe_roll_stale_timeslot(
        client, cart_context, resolved_address=address, log_store=log_store, input_fn=input_fn, print_fn=print_fn
    )

    if not confirm_no_blocking_validations(cart_context, input_fn=input_fn, print_fn=print_fn):
        print_fn("Aborted: fix the delivery context (e.g. run 'silpo-agent delivery') and try again.")
        return 1

    if no_reorder:
        substitution_result = SubstitutionResult(items=[], substitutions=[], unavailable=[])
    else:
        orders_response = client.call("silpo_get_my_online_orders", {"limit": min(last, 100)}) or []
        orders = orders_response.get("orders", []) if isinstance(orders_response, dict) else orders_response
        try:
            typical_items = derive_typical_items(orders, last=last, threshold=threshold)
        except InsufficientOrderHistoryError as exc:
            print(f"smart-cart: {exc}", file=sys.stderr)
            return 1

        substitution_result = resolve_substitutions(
            client, log_store, typical_items, cart_context, input_fn=input_fn, print_fn=print_fn
        )
    items = substitution_result.items
    typical_ids = {item.product_id for item in items}

    fav_products = fetch_favorite_products(client, cart_context)
    favorite_deals = list_favorites_deals(
        client, log_store, input_fn=input_fn, print_fn=print_fn, cart_context=cart_context, products=fav_products
    )
    favorite_items = [
        TypicalItem(product_id=deal.product_id, frequency=0.0, last_known_price=deal.price, name=deal.name)
        for deal in favorite_deals
        if deal.product_id and deal.product_id not in typical_ids
    ]
    favorite_ids = {item.product_id for item in favorite_items}

    # Ticket 04: norm top-up. Categories already covered by a typical item
    # or a favorites-deal addition (real id intersection, not "did we search
    # for the same id") are skipped; the rest get a proposed addition, shown
    # and gated behind its own [y/N] before joining the single write_cart
    # call below.
    covered_ids = typical_ids | favorite_ids
    month = _current_month()
    norms = get_norms(basket_type, month=month)
    uncovered_norms = find_uncovered_categories(client, cart_context, norms, covered_ids, print_fn=print_fn)
    norm_result = resolve_norm_top_up_items(
        client, cart_context, uncovered_norms, people, month=month, print_fn=print_fn
    )
    # Defensive: a norm search can in principle resurface a product already
    # going into the cart (e.g. the category-coverage cap missed it) --
    # dropped here rather than risking a duplicate cart line.
    norm_candidates = [item for item in norm_result.items if item.product_id not in covered_ids]

    # Cart-dedupe: lines already in the real cart add 0.00 when re-proposed,
    # but the --fill-to projection and the --budget trim below both count
    # pending items at face value -- without this, a fill run on a non-empty
    # cart overstates the projection ("Already at 3871 of 3000" against a
    # real 1960) and never engages. write_cart drops dupes anyway as a last
    # line of defense; this just makes the projections honest first.
    already_in_cart = {p.get("productId") for p in cart_context.products}
    items = [item for item in items if item.product_id not in already_in_cart]
    favorite_items = [item for item in favorite_items if item.product_id not in already_in_cart]
    norm_candidates = [item for item in norm_candidates if item.product_id not in already_in_cart]

    norm_items: list[TypicalItem] = []
    if norm_candidates:
        print_fn("Adding from norms:")
        for item in norm_candidates:
            note = (
                " (out of season -- expect a higher price than usual)"
                if item in norm_result.out_of_season_items
                else ""
            )
            print_fn(f"  - {item.name or item.product_id}: {item.last_known_price:.2f} x{item.quantity}{note}")
        confirm_input = input_fn or input
        answer = confirm_input("Add these norm top-up items to the cart? [y/N] ").strip().lower()
        if answer in ("y", "yes"):
            norm_items = norm_candidates
    norm_ids = {item.product_id for item in norm_items}

    # Ticket: --fill-to. A final source layered on top, greedily filling
    # toward the target from a priority pool: (1) the user's favorited
    # products at any price (a known preference beats a random store deal),
    # then -- only if favorites fell short -- (2) store-wide deals walked in
    # discount-% order (scan_deals's own sort). Each is taken only if it
    # still fits and isn't already in the cart or a pending add; scanning
    # continues past a miss, since a cheaper later item may still fit.
    # `projected` counts price*quantity: a pending typical line carries its
    # historical mean quantity and a norm line scales with --people, so the
    # real payable is what the target is measured against. Mutually exclusive
    # with --budget, so the trim path below never runs when this does.
    fill_items: list[TypicalItem] = []
    fill_sources: dict[str, str] = {}
    if fill_to is not None:
        pending = items + favorite_items + norm_items
        projected = (cart_context.total_after_discounts or 0.0) + sum(
            i.last_known_price * i.quantity for i in pending
        )
        if projected >= fill_to:
            print_fn(f"Already at {projected:.2f} of {fill_to:.2f} target; nothing to fill.")
        else:
            blocked_ids = {p.get("productId") for p in cart_context.products} | {i.product_id for i in pending}
            fill_candidates: list[tuple[str, TypicalItem]] = []

            def _consider(source: str, pid, name, price) -> None:
                nonlocal projected
                if pid and pid not in blocked_ids and price is not None and projected + price <= fill_to:
                    fill_candidates.append(
                        (source, TypicalItem(product_id=pid, frequency=0.0, last_known_price=price, name=name or pid))
                    )
                    blocked_ids.add(pid)
                    projected += price

            for product in fav_products:
                _consider("fav", product.get("id"), product.get("name"), product.get("price"))
            # Only pay for the store-wide deal scan (1 promotions call + 1
            # products call per active campaign) if favorites fell short.
            if projected < fill_to:
                for deal in scan_deals(client, cart_context, limit=100):
                    _consider("deal", deal.product_id, deal.name, deal.price)

            if fill_candidates:
                print_fn(f"Filling toward {fill_to:.2f}:")
                for source, item in fill_candidates:
                    print_fn(f"  - [{source}] {item.name or item.product_id}: {item.last_known_price:.2f}")
                confirm_input = input_fn or input
                answer = confirm_input("Add these fill-to-budget items to the cart? [y/N] ").strip().lower()
                if answer in ("y", "yes"):
                    fill_items = [item for _, item in fill_candidates]
                    fill_sources = {item.product_id: source for source, item in fill_candidates}
                if projected < fill_to:
                    print_fn(
                        f"Reached {projected:.2f} of {fill_to:.2f} target "
                        f"({len(fill_candidates)} item(s) fit; pool exhausted)."
                    )
            else:
                print_fn(f"No fill items found for the {fill_to:.2f} target (still at {projected:.2f}).")
    fill_ids = {item.product_id for item in fill_items}

    trimmed_by_source: list[tuple[str, str, float]] = []
    if budget is not None:
        already_spent = cart_context.total_after_discounts or 0.0
        cart_items, trimmed_by_source = trim_by_source_priority(
            [("norm", norm_items), ("favorite", favorite_items), ("typical", items)], budget, already_spent
        )
    else:
        cart_items = items + favorite_items + norm_items + fill_items

    report = write_cart(client, cart_items, cart_context, input_fn=input_fn, print_fn=print_fn)

    for original_id, replacement_id in substitution_result.substitutions:
        print(f"Substituted {original_id} -> {replacement_id}")
    if substitution_result.unavailable:
        print(f"Unavailable ({len(substitution_result.unavailable)}): {', '.join(substitution_result.unavailable)}")

    if report.aborted:
        return 1

    if trimmed_by_source:
        print(f"Trimmed {len(trimmed_by_source)} item(s) to fit budget {budget:.2f}:")
        for source, product_id, price in trimmed_by_source:
            print(f"  - [{source}] {product_id}: {price:.2f}")

    # Ticket 02/04 AC: report lists typical items, favorites-deals, and norm
    # additions distinctly, so the user can tell which source added what.
    typical_added = [
        (pid, price)
        for pid, price in report.items_added
        if pid not in favorite_ids and pid not in norm_ids and pid not in fill_ids
    ]
    favorite_added = [(pid, price) for pid, price in report.items_added if pid in favorite_ids]
    norm_added = [(pid, price) for pid, price in report.items_added if pid in norm_ids]
    fill_added = [(pid, price) for pid, price in report.items_added if pid in fill_ids]

    print(f"Added {len(typical_added)} typical item(s):")
    for product_id, price in typical_added:
        print(f"  - {product_id}: {price:.2f}")
    print(f"Added {len(favorite_added)} favorited deal(s):")
    for product_id, price in favorite_added:
        print(f"  - {product_id}: {price:.2f}")
    print(f"Added {len(norm_added)} norm item(s):")
    for product_id, price in norm_added:
        print(f"  - {product_id}: {price:.2f}")
    print(f"Added {len(fill_added)} fill-to-budget item(s):")
    for product_id, price in fill_added:
        print(f"  - [{fill_sources[product_id]}] {product_id}: {price:.2f}")
    print(f"Total: {report.total:.2f}")
    print("Check your cart: https://silpo.ua/basket")
    return 0


def _run_delivery(client, log_store, input_fn, print_fn, keep_address: bool = False, yes: bool = False) -> int:
    if yes:
        # Auto-answer every prompt: address confirm -> proposed, and every
        # numbered pick (delivery type, branch/office, timeslot) -> "1"
        # (first == nearest). With --keep-address this is a one-shot roll of
        # a stale timeslot to the nearest available. Free-text prompts (a
        # brand-new address, NovaPoshta settlement search) can't be
        # auto-answered -- see _auto_yes_input_fn / the `yes` guard in
        # run_delivery_settings.
        input_fn = _auto_yes_input_fn(print_fn or print)
    result = run_delivery_settings(
        client, log_store, input_fn=input_fn, print_fn=print_fn, keep_address=keep_address, yes=yes
    )
    return 0 if result.applied else 1


def _run_cart_edit_replace(client, cart_context, old_slug, new_slug, print_fn) -> int:
    """Non-interactive swap (issue #50): both arguments are slugs. The new
    one resolves through `cart_editor.resolve_product_by_slug`, a real
    per-slug lookup -- the old path used the id as a free-text search query,
    which issue #18 documents as usually returning nothing."""
    new_product = resolve_product_by_slug(client, cart_context, new_slug)
    if new_product is None:
        print_fn(f"cart edit: replacement product {new_slug!r} not found")
        return 1
    try:
        result = swap_cart_item(client, cart_context, old_slug, new_product)
    except CartEditError as exc:
        print_fn(f"cart edit: {exc}")
        return 1
    print_fn(f"Replaced {result.removed_slug} with {result.added_slug} ({result.added_price:.2f})")
    return 0


def _run_cart_edit_add(client, cart_context, new_slug, print_fn, quantity: float = 1) -> int:
    """Non-interactive add: adds NEW_SLUG as a brand-new cart line (quantity
    --quantity, default 1), without removing anything. Errors (no MCP
    mutation made) if the slug doesn't resolve, is already in the cart, or
    --quantity isn't a positive number -- see add_cart_item."""
    if quantity <= 0:
        print_fn(f"cart edit: --quantity must be a positive number, got {quantity}")
        return 1
    new_product = resolve_product_by_slug(client, cart_context, new_slug)
    if new_product is None:
        print_fn(f"cart edit: product {new_slug!r} not found")
        return 1
    try:
        result = add_cart_item(client, cart_context, new_product, quantity=quantity)
    except CartEditError as exc:
        print_fn(f"cart edit: {exc}")
        return 1
    quantity_display = int(quantity) if quantity == int(quantity) else quantity
    print_fn(f"Added {result.added_slug} x{quantity_display} ({result.added_price:.2f} each)")
    return 0


def _run_cart_edit_qty(client, cart_context, slug, quantity_str: str, print_fn) -> int:
    """Non-interactive: sets SLUG's existing cart line quantity to the
    absolute value NUM (a set, not a delta -- unlike --add's addQuantity=True
    mechanism), zero prompts. Errors (no MCP mutation made) if NUM isn't a
    positive number, or if SLUG isn't already a line in the cart -- see
    set_cart_item_quantity."""
    try:
        quantity = float(quantity_str)
    except ValueError:
        print_fn(f"cart edit: --qty quantity must be a number, got {quantity_str!r}")
        return 1
    if quantity <= 0:
        print_fn(f"cart edit: --qty quantity must be a positive number, got {quantity}")
        return 1
    try:
        result = set_cart_item_quantity(client, cart_context, slug, quantity)
    except CartEditError as exc:
        print_fn(f"cart edit: {exc}")
        return 1
    old_display = int(result.old_quantity) if result.old_quantity == int(result.old_quantity) else result.old_quantity
    new_display = int(result.new_quantity) if result.new_quantity == int(result.new_quantity) else result.new_quantity
    line_total = result.added_price * result.new_quantity
    print_fn(f"{result.added_slug}: {old_display} -> {new_display} ({line_total:.2f})")
    return 0


def _run_cart_edit_remove(client, cart_context, slug, print_fn) -> int:
    """Non-interactive delete: removes SLUG's cart line, zero prompts,
    nothing added back. Errors (no MCP mutation made) if the slug isn't
    actually in the cart -- see remove_cart_item."""
    try:
        result = remove_cart_item(client, cart_context, slug)
    except CartEditError as exc:
        print_fn(f"cart edit: {exc}")
        return 1
    print_fn(f"Removed {result.removed_slug} ({result.removed_price:.2f})")
    return 0


def _pick_free_text_replacement(client, cart_context, input_fn, print_fn) -> dict | None:
    """Free-text search path (issue #30): prompts for search terms, shows
    matching candidates, lets the user pick one. Returns the chosen product
    record, or None (with an explanatory message already printed) if the
    search comes up empty or the pick is out of range."""
    query = input_fn("Search for a replacement: ").strip()
    candidates = search_replacement_candidates(client, cart_context, query) if query else []
    if not candidates:
        print_fn(f"cart edit: no results for {query!r}")
        return None

    print_fn("Candidates:")
    for i, candidate in enumerate(candidates, start=1):
        print_fn(f"{i}. {candidate.get('name')} ({candidate.get('price')})")
    pick = input_fn("Pick a replacement: ").strip()
    pick_idx = int(pick) if pick.isdigit() else None
    if not pick_idx or not (1 <= pick_idx <= len(candidates)):
        print_fn(f"No candidate numbered {pick!r}.")
        return None
    return candidates[pick_idx - 1]


def _pick_promo_replacement(candidates, input_fn, print_fn) -> dict | None:
    """Promo-browse path (issue #31): shows the (already non-empty) list of
    `PromoCandidate`s from `find_promo_alternatives` and lets the user pick
    one, converted to the plain product-record shape `swap_cart_item`
    expects. Returns None (with a message already printed) if the pick is
    out of range."""
    print_fn("Promo alternatives:")
    for i, candidate in enumerate(candidates, start=1):
        print_fn(f"{i}. {candidate.name}: {candidate.price:.2f} (was {candidate.old_price:.2f})")
    pick = input_fn("Pick a promo alternative: ").strip()
    pick_idx = int(pick) if pick.isdigit() else None
    if not pick_idx or not (1 <= pick_idx <= len(candidates)):
        print_fn(f"No candidate numbered {pick!r}.")
        return None
    chosen = candidates[pick_idx - 1]
    return {
        "id": chosen.product_id,
        "slug": chosen.slug,
        "name": chosen.name,
        "price": chosen.price,
        "companyId": chosen.company_id,
        "branchId": chosen.branch_id,
    }


def _run_cart_edit_interactive(client, cart_context, input_fn, print_fn) -> int:
    if not cart_context.products:
        print_fn("Your cart is empty; nothing to edit.")
        return 0

    print_fn("Current cart items:")
    for i, product in enumerate(cart_context.products, start=1):
        print_fn(f"{i}. {product.get('name') or product.get('productId')}")
    choice = input_fn("Pick an item to replace: ").strip()
    idx = int(choice) if choice.isdigit() else None
    if not idx or not (1 <= idx <= len(cart_context.products)):
        print_fn(f"No item numbered {choice!r}.")
        return 1
    old_product = cart_context.products[idx - 1]
    old_slug = old_product.get("slug")

    mode = input_fn("Replace via [1] free-text search or [2] promo alternatives? [1/2] ").strip()
    if mode == "2":
        promo_candidates = find_promo_alternatives(client, cart_context, old_slug) if old_slug else []
        if promo_candidates:
            chosen = _pick_promo_replacement(promo_candidates, input_fn, print_fn)
        else:
            print_fn("cart edit: no discounted alternatives found for this item; falling back to free-text search.")
            chosen = _pick_free_text_replacement(client, cart_context, input_fn, print_fn)
    else:
        chosen = _pick_free_text_replacement(client, cart_context, input_fn, print_fn)

    if chosen is None:
        return 1

    old_label = old_product.get("name") or old_slug
    new_label = chosen.get("name") or chosen.get("slug") or chosen.get("id")
    confirm = input_fn(f"Replace {old_label} with {new_label}? [y/N] ").strip().lower()
    if confirm not in ("y", "yes"):
        print_fn("Aborted: cart left unchanged.")
        return 0

    try:
        result = swap_cart_item(client, cart_context, old_slug, chosen)
    except CartEditError as exc:
        print_fn(f"cart edit: {exc}")
        return 1
    # Free-text search results aren't guaranteed to carry a slug, so fall
    # back to the label already shown to the user rather than printing "None".
    print_fn(f"Replaced {result.removed_slug} with {result.added_slug or new_label} ({result.added_price:.2f})")
    return 0


def _run_cart_edit(
    client,
    log_store,
    input_fn,
    print_fn,
    replace: list[str] | None,
    add: str | None = None,
    quantity: float = 1,
    qty: list[str] | None = None,
    remove: str | None = None,
) -> int:
    cart_context = resolve_cart_context(client, input_fn=input_fn, print_fn=print_fn, log_store=log_store)
    if not cart_context.shopping_cart_id:
        print_fn("cart edit: no cart resolved; nothing to edit")
        return 1

    if replace is not None:
        old_id, new_id = replace
        return _run_cart_edit_replace(client, cart_context, old_id, new_id, print_fn)

    if add is not None:
        return _run_cart_edit_add(client, cart_context, add, print_fn, quantity=quantity)

    if qty is not None:
        slug, new_qty = qty
        return _run_cart_edit_qty(client, cart_context, slug, new_qty, print_fn)

    if remove is not None:
        return _run_cart_edit_remove(client, cart_context, remove, print_fn)

    # Only the interactive path (no --replace/--add/--qty/--remove flag)
    # gates on validation errors -- the flag-based paths are documented as
    # zero-prompt/non-interactive (SKILL.md), so blocking on `input_fn` here
    # would hang automation that relies on that contract. The validation
    # itself was still printed above via resolve_cart_context regardless.
    if not confirm_no_blocking_validations(cart_context, input_fn=input_fn, print_fn=print_fn):
        print_fn("Aborted: fix the delivery context (e.g. run 'silpo-agent delivery') and try again.")
        return 1

    return _run_cart_edit_interactive(client, cart_context, input_fn, print_fn)


def _run_clear_context(log_store, token_store, input_fn, print_fn, *, yes: bool = False) -> int:
    if not yes:
        answer = input_fn(
            "This will permanently delete your local reorder history, substitution memory, and log you out "
            "(cached OAuth token). Continue? [y/N] "
        ).strip().lower()
        if answer not in ("y", "yes"):
            print_fn("Aborted: local data left unchanged.")
            return 0
    log_store.clear()
    token_store.clear()
    print_fn("Cleared local reorder history, substitution memory, and logged out.")
    return 0


def _run_cart(client, log_store, input_fn, print_fn) -> int:
    cart_context = resolve_cart_context(client, input_fn=input_fn, log_store=log_store, print_fn=print_fn)
    for line in format_cart(cart_context):
        print_fn(line)
    return 0


def _run_deals(client, limit, log_store, input_fn, print_fn, category=None) -> int:
    cart_context = resolve_cart_context(client, log_store=log_store, input_fn=input_fn, print_fn=print_fn)
    if category is not None:
        # Issue #05: warn when --category only matched via the substring
        # fallback (e.g. "Вино" -> "Виноград") -- silent otherwise means the
        # user only notices something's off once the results look wrong.
        match = resolve_category(client, cart_context, category)
        if match is not None and not match.exact:
            print_fn(f'matched category "{match.title}" for query "{category}"')
    try:
        deals = scan_deals(client, cart_context, limit=limit, category=category)
    except CategoryNotFoundError as exc:
        print_fn(f"deals: no category matching {str(exc)!r} found")
        return 1
    if not deals:
        print_fn("No current deals found.")
        return 0
    for deal in deals:
        line = f"{deal.name}: {deal.price:.2f} (was {deal.old_price:.2f}, -{deal.discount_pct:.0f}%)"
        # Issue #50: the slug is what `cart edit --replace` takes, so a deal
        # is only actionable with it printed. Omitted when absent.
        if deal.slug:
            line += f"  {deal.slug}"
        print_fn(line)
    return 0


def _run_deals_list_categories(client, log_store, input_fn, print_fn) -> int:
    cart_context = resolve_cart_context(client, log_store=log_store, input_fn=input_fn, print_fn=print_fn)
    for title in list_category_titles(client, cart_context):
        print_fn(title)
    return 0


def _run_coupons(client) -> int:
    lines = list_coupons(client)
    if not lines:
        print("No active coupons found.")
        return 0
    for line in lines:
        print(line.format())
    return 0


def _run_favorites_deals(client, log_store, input_fn, print_fn) -> int:
    deals = list_favorites_deals(client, log_store, input_fn=input_fn, print_fn=print_fn)
    if not deals:
        print_fn("No discounted favorites found.")
        return 0
    for deal in deals:
        print_fn(deal.format())
    return 0


def _run_cart_promos(client, log_store, input_fn, print_fn) -> int:
    """`cart promos` (issue #28): read-only -- for every item currently in
    the cart, shows real promo alternatives via the Similar-Products Promo
    Finder (promo_finder.py). Never calls a cart-mutating tool."""
    cart_context = resolve_cart_context(client, input_fn=input_fn, log_store=log_store, print_fn=print_fn)
    if not cart_context.products:
        print_fn("Your cart is empty.")
        return 0

    for item in cart_context.products:
        name = item.get("name") or item.get("productId") or "?"
        slug = item.get("slug")
        # Issue #50: both halves of a swap must be addressable -- the cart
        # item's slug is `--replace`'s *old* argument, each alternative's is
        # the *new* one.
        print_fn(f"{name}:  {slug}" if slug else f"{name}:")
        candidates = find_promo_alternatives(client, cart_context, slug) if slug else []
        if not candidates:
            print_fn("  no discounted alternatives found.")
            continue
        for candidate in candidates:
            line = (
                f"  - {candidate.name}: {candidate.price:.2f} (was {candidate.old_price:.2f}, "
                f"-{candidate.discount:.2f})"
            )
            if candidate.slug:
                line += f"  {candidate.slug}"
            print_fn(line)
    return 0


def _run_search(client, log_store, query: str, limit: int, input_fn, print_fn) -> int:
    if not query.strip():
        print_fn("search: query must not be empty")
        return 1
    hits = run_search(client, log_store, query, limit, input_fn=input_fn, print_fn=print_fn)
    if not hits:
        print_fn(f"No products found for {query!r}.")
        return 0
    for hit in hits:
        print_fn(hit.format())
    return 0


def _run_cart_clear(client, log_store, input_fn, print_fn, *, yes: bool = False) -> int:
    cart_context = resolve_cart_context(client, input_fn=input_fn, log_store=log_store, print_fn=print_fn)
    if not cart_context.shopping_cart_id:
        print_fn("cart clear: no cart resolved; nothing to clear")
        return 1
    if not cart_context.products:
        print_fn("Your cart is already empty.")
        return 0
    if not yes:
        answer = input_fn(f"Clear {len(cart_context.products)} item(s) from your cart? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print_fn("Aborted: cart left unchanged.")
            return 0
    try:
        removed = clear_cart(client, cart_context)
    except CartEditError as exc:
        print_fn(f"cart clear: {exc}")
        return 1
    print_fn(f"Cleared {removed} item(s).")
    return 0


def _run_favorites(client, log_store, input_fn, print_fn) -> int:
    lines = list_favorites(client, log_store, input_fn=input_fn, print_fn=print_fn)
    if not lines:
        print_fn("No favorites found.")
        return 0
    for line in lines:
        print_fn(line.format())
    return 0


def _run_favorites_add(client, log_store, slug: str, input_fn, print_fn) -> int:
    cart_context = resolve_cart_context(client, input_fn=input_fn, log_store=log_store, print_fn=print_fn)
    try:
        added = add_favorite(client, cart_context, slug)
    except FavoriteError as exc:
        print_fn(f"favorites add: {exc}")
        return 1
    print_fn(f"Added {added.slug or added.name} to favorites.")
    return 0


def _run_favorites_remove(client, log_store, slug: str, input_fn, print_fn) -> int:
    cart_context = resolve_cart_context(client, input_fn=input_fn, log_store=log_store, print_fn=print_fn)
    try:
        removed = remove_favorite(client, cart_context, slug)
    except FavoriteError as exc:
        print_fn(f"favorites remove: {exc}")
        return 1
    print_fn(f"Removed {removed.slug or removed.name} from favorites.")
    return 0


def _run_orders(client, log_store, limit: int, *, offline: bool = False, input_fn=None, print_fn=None) -> int:
    summaries = run_orders(client, log_store, limit, offline=offline, input_fn=input_fn, print_fn=print_fn)
    if not summaries:
        print_fn("No orders found.")
        return 0
    for summary in summaries:
        print_fn(summary.format())
    return 0


def _run_loyalty(client, print_fn) -> int:
    for line in get_loyalty_summary(client).format():
        print_fn(line)
    return 0


_TOP_LEVEL_EPILOG = """\
First run triggers a one-time browser login (OAuth2.1+PKCE against
mcp.silpo.ua); the token is cached in a local file afterward, so
later runs don't re-prompt until it expires.

running with no subcommand is the same as 'cart': shows your current real
cart -- delivery address/type/timeslot, items, payable total, bonus balance.

commands:
  cart            show your current real cart: items, payable total, bonus balance (read-only)
  cart edit       manually replace one cart item with another, or add a new one
  cart promos     show real promo alternatives for every item in your cart (read-only)
  cart clear      empty your real cart (asks for confirmation)
  search          free-text product search in your delivery context (read-only, prints slugs)
  favorites       list all your favorited products (read-only); `favorites add/remove` to manage
  orders          list your recent online orders (read-only); `--offline` for in-store receipts
  loyalty         bonus balance, promos, promo codes, certificates (read-only)
  reorder         rebuild your cart from your typical (frequently-bought) items
  smart-cart      reorder, plus discounted favorites and a norm top-up (--people/--basket-type/--budget/--fill-to)
  delivery        explicitly set your delivery address, delivery type, and timeslot
  clear-context   wipe your local reorder history, substitution memory, and cached login
  update          update the installed CLI
  login           sign in or refresh the cached login
  logout          remove the locally cached login
  coupons         list your active loyalty coupons (read-only)
  deals           show the best current store-wide discounts (read-only)
  favorites-deals list your favorited products currently on discount (read-only)

run 'silpo-agent reorder --help' for reorder's flags and examples.
"""

_CLEAR_CONTEXT_EPILOG = """\
deletes the local Reorder Log and Substitution Memory (~/.silpo-agent/
reorder_log.json) and the cached OAuth token in its local file, after
asking for confirmation -- declining leaves everything untouched. Never
touches your real Silpo cart or the Silpo servers (no MCP calls). The next
command that needs a token triggers a fresh browser login.

pass --yes (-y) to skip the confirmation prompt and clear immediately.
"""

_DELIVERY_EPILOG = """\
what it does, in order:
  1. confirms your delivery address (same address confirmation as reorder --
     proposes the first saved address, or pick a different one/type a new one)
  2. lists delivery types available at that address and asks you to pick one
     -- DeliveryHome (regular home delivery), SelfPickup, and NovaPoshta are
     supported end to end; picking anything else stops here without
     changing anything
       - SelfPickup: lists the nearest pickup branches to your address and
         asks you to pick one
       - NovaPoshta: asks for a city/settlement to search, then an office or
         parcel locker in it
  3. lists real available timeslots at that delivery type's branch and asks
     you to pick one
  4. applies the address, delivery type, and timeslot together in a single
     update to your real Silpo cart
  5. reports which items already in your cart are now unavailable under the
     new delivery context -- purely informational, nothing is removed or
     swapped automatically

--keep-address skips steps 1-2 entirely: it reuses the delivery address and
delivery type already on your cart and only re-picks the timeslot (step 3),
then applies (steps 4-5). Use it when a timeslot went stale
(timeslot.not_found) but the address is still right. Aborts cleanly if the
cart has no existing address/type to reuse -- run plain `delivery` then.

--yes / -y runs the numbered-pick paths non-interactively: the proposed
address is confirmed and every numbered pick (delivery type, pickup branch,
timeslot) takes the first/nearest option. It can't answer a free-text
prompt, so --yes covers DeliveryHome and SelfPickup but not NovaPoshta
(settlement search) or a brand-new address -- those abort with a clear
message; run `delivery` interactively for them. `delivery --keep-address
--yes` is therefore a one-shot "roll my stale timeslot to the nearest
available slot".

`reorder` and `smart-cart` also detect a stale timeslot on their own: when
it's the only problem with your cart they offer to roll it to the nearest
slot before continuing (automatic under their own --yes).

an invalid or out-of-range choice at any step aborts cleanly without
applying anything.
"""

_CART_EDIT_EPILOG = """\
what it does, in order (interactive, no flags):
  1. lists the items currently in your real cart, numbered
  2. asks which one to replace
  3. asks how to find the replacement:
       [1] free-text search -- shows matching candidates (plastic bags are
           never shown as candidates)
       [2] promo alternatives -- reuses `cart promos`'s Similar-Products
           Promo Finder for the specific item being replaced, showing only
           genuinely discounted candidates. If it finds none, falls back to
           the free-text search instead of erroring.
  4. asks you to confirm the swap
  5. removes the old item and adds the new one (silpo_remove_cart_products
     then silpo_add_or_update_cart_products -- there's no in-place "update
     this line" call) -- the old item is never removed until the new one is
     confirmed to exist, so a failed/declined swap always leaves the cart
     untouched

non-interactive scripting:
  silpo-agent cart edit --replace <old-slug> <new-slug>
performs the same swap with zero prompts. both arguments are product slugs,
exactly as printed by `cart`, `deals`, `favorites-deals` and `cart promos` --
copy one from there rather than constructing it, slugs are generated by Silpo
and cannot be derived from a product name.

<old-slug> is matched against your cart's own lines, locally, with no network
call. <new-slug> is resolved via silpo_get_product_details, a real per-slug
lookup that also carries back the companyId/branchId the cart write needs.

an old slug not actually in your cart, or a new slug that resolves to
nothing, errors clearly and leaves the cart untouched.

adding a brand-new item, no swap:
  silpo-agent cart edit --add <new-slug> [--quantity NUM]
adds <new-slug> as a new cart line (quantity 1, or --quantity -- accepts a
number like 0.5 for weighted products), without
removing anything. mutually exclusive with --replace; --quantity is only
valid together with --add. errors instead of touching the cart if
<new-slug> is already a line in your cart -- rerunning --add would otherwise
have to guess whether you wanted +N or to leave it alone; use --replace or
reorder for an item already in your cart.

changing the quantity of an item already in your cart:
  silpo-agent cart edit --qty <slug> <num>
sets that cart line's quantity to <num> -- an absolute set, not a delta (so
--qty milk 3 always leaves you with 3, regardless of what was there before).
<num> accepts a number like 0.5 or 1.5 for weighted products. mutually
exclusive with --replace/--add/--remove. errors instead of touching the cart
if <slug> isn't already a line in it -- use --add to add it first.

removing an item, no replacement:
  silpo-agent cart edit --remove <slug>
removes <slug>'s cart line, zero prompts, nothing added back. mutually
exclusive with --replace/--add/--qty. errors instead of touching the cart if
<slug> isn't actually a line in your cart.
"""

_REORDER_EPILOG = """\
what it does, in order:
  1. confirms your delivery address (proposes the first saved address;
     you can pick a different one or type a new one)
  2. looks at your last --last online orders, keeps items that appear in
     at least --threshold share of them ("typical items")
  3. if your cart's timeslot has gone stale (timeslot.not_found) and that's
     the only problem, offers to roll it to the nearest available slot
     before continuing (automatic under --yes); anything else still gates
     with a plain "continue anyway?" as before
  4. checks each typical item is still in stock; auto-substitutes when
     there's exactly one replacement, asks you when there's more than one
     (and remembers your answer for next time)
  5. if --optimize promos was passed: applies any available loyalty
     bonuses to the cart
  6. warns you before touching a non-empty cart (never silently merges
     or clears it) -- decline aborts with the cart untouched
  7. if --budget was passed: trims your least-frequent typical items
     until the total fits
  8. adds the final item set to your real Silpo cart and prints a report

it only ever fills the cart -- it never checks out or pays. that step is
always manual, in the Silpo app or on silpo.ua.

examples:
  # typical items = bought in at least half of your last 10 orders
  silpo-agent reorder --last 10 --threshold 0.5

  # same, but cap the total spend at 1500 UAH
  silpo-agent reorder --last 10 --threshold 0.5 --budget 1500

  # same, plus apply any available loyalty bonuses to the cart
  silpo-agent reorder --last 10 --threshold 0.5 --optimize promos

  # non-interactive: auto-confirm every prompt (address, cart warning, substitution picks)
  silpo-agent reorder --last 10 --threshold 0.5 --yes
"""


def main(
    argv: list[str] | None = None, *, client=None, log_store=None, token_store=None, input_fn=None, print_fn=None
) -> int:
    input_fn = input_fn or input
    print_fn = print_fn or print
    parser = argparse.ArgumentParser(
        prog="silpo-agent",
        description="Personal CLI wrapper over the Silpo MCP server -- rebuilds your grocery cart from what you "
        "usually buy, instead of re-typing the same list every week.",
        epilog=_TOP_LEVEL_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {version('silpo-agent-cli')}"
    )
    subparsers = parser.add_subparsers(dest="command")
    reorder_parser = subparsers.add_parser(
        "reorder",
        help="Rebuild the cart from your typical items",
        description="Rebuild your Silpo cart from the products you buy most consistently, based on your real "
        "online order history. Fills the cart only -- checkout/payment is always a manual step.",
        epilog=_REORDER_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    reorder_parser.add_argument(
        "--last",
        type=int,
        required=True,
        metavar="N",
        help="How many of your most recent online orders to consider. "
        "Errors out (without touching the cart) if you have fewer than N orders.",
    )
    reorder_parser.add_argument(
        "--threshold",
        type=float,
        required=True,
        metavar="0-1",
        help="Minimum share of the --last orders a product must appear in to count as a 'typical item' "
        "(e.g. 0.5 = bought in at least half of them).",
    )
    reorder_parser.add_argument(
        "--budget",
        type=float,
        default=None,
        metavar="UAH",
        help="Optional spend cap in UAH. If the typical-item total exceeds it, the least-frequently-bought "
        "items are trimmed first until it fits. Omit to add everything and just report the total.",
    )
    reorder_parser.add_argument(
        "--optimize",
        choices=["promos"],
        default=None,
        help="Opt-in only -- omitting this flag makes zero promo-related calls. "
        "'promos' applies any available loyalty bonuses to the cart before checkout.",
    )
    reorder_parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Non-interactive: auto-confirm the proposed delivery address, auto-confirm adding to a "
        "non-empty cart, and auto-pick the first candidate on any substitution with multiple replacements. "
        "Every auto-answered prompt is still printed, and the final report still lists the address used, "
        "substitutions made, and items added -- nothing is decided silently.",
    )

    smart_cart_parser = subparsers.add_parser(
        "smart-cart",
        help="Rebuild the cart from your typical items, plus discounted favorites and a norm top-up",
        description="Rebuild your Silpo cart from your typical items (same as `reorder`), plus add any of your "
        "favorited products currently on discount that aren't already in the cart, plus a norm top-up: for any "
        "grocery category not covered by the above, propose products sized to --people/--basket-type, gated "
        "behind their own confirmation. --budget trims the result down to a cap; --fill-to (mutually exclusive "
        "with --budget) instead tops it UP toward a target spend with the best store-wide deals. Fills the cart "
        "only -- checkout/payment is always a manual step.",
    )
    smart_cart_parser.add_argument(
        "--last",
        type=int,
        default=None,
        metavar="N",
        help="How many of your most recent online orders to consider. Required unless --no-reorder is set. "
        "Errors out (without touching the cart) if you have fewer than N orders.",
    )
    smart_cart_parser.add_argument(
        "--threshold",
        type=float,
        default=None,
        metavar="0-1",
        help="Minimum share of the --last orders a product must appear in to count as a 'typical item' "
        "(e.g. 0.5 = bought in at least half of them). Required unless --no-reorder is set.",
    )
    smart_cart_parser.add_argument(
        "--no-reorder",
        action="store_true",
        help="Skip typical items (order history) entirely -- cart is built from discounted favorites and "
        "the norm top-up only. --last/--threshold aren't needed with this.",
    )
    smart_cart_parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Non-interactive: auto-confirm the proposed delivery address, auto-confirm adding to a "
        "non-empty cart, auto-pick the first candidate on any substitution with multiple replacements, and "
        "auto-confirm the proposed norm top-up and --fill-to additions.",
    )
    smart_cart_parser.add_argument(
        "--people",
        type=int,
        default=1,
        metavar="N",
        help="Household size used to scale norm top-up quantities (quantity_per_person * N). Must be a "
        "positive integer. Default: 1.",
    )
    smart_cart_parser.add_argument(
        "--basket-type",
        choices=["basic", "eco", "premium"],
        default="eco",
        help="Which household norm dataset to top up uncovered categories from. Default: eco.",
    )
    smart_cart_parser.add_argument(
        "--budget",
        type=float,
        default=None,
        metavar="UAH",
        help="Optional spend cap in UAH. If the combined total exceeds it, items are trimmed by source "
        "priority: norm top-up items first (guesses, not known purchases), then favorited deals, then "
        "typical items as the last resort -- lowest-frequency-first within each source. Omit to add "
        "everything and just report the total.",
    )
    smart_cart_parser.add_argument(
        "--fill-to",
        type=float,
        default=None,
        metavar="UAH",
        help="Optional target spend in UAH (must be positive). Mutually exclusive with --budget. After the "
        "typical/favorite/norm sources settle, tops the cart UP toward this target from a priority pool -- your "
        "favorited products first, then the biggest store-wide deals -- taking each that still fits (none "
        "already in the cart or a pending add), gated behind a single [y/N] confirmation.",
    )

    cart_parser = subparsers.add_parser(
        "cart",
        help="Show your current real cart (read-only); `cart edit`/`cart promos` for more",
        description="Show the current real Silpo cart: items (name/quantity/price/stock), the amount actually "
        "payable (totalAfterDiscounts, never the pre-discount total), any cart validations (stock/timeslot "
        "problems), and your loyalty bonus balance -- the default when no further subcommand is given. "
        "`cart edit` manually replaces one item with another; `cart promos` shows real promo alternatives "
        "for every item.",
    )
    cart_subparsers = cart_parser.add_subparsers(dest="cart_command")
    edit_parser = cart_subparsers.add_parser(
        "edit",
        help="Replace one cart item with another, add a brand-new one, or remove one outright",
        description="Replace one item in your real cart with another -- interactively (list current items, "
        "free-text search a replacement, confirm) or non-interactively via --replace for scripting. --add adds "
        "a new item without removing anything. --remove deletes a line without adding a replacement.",
        epilog=_CART_EDIT_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    edit_group = edit_parser.add_mutually_exclusive_group()
    edit_group.add_argument(
        "--replace",
        nargs=2,
        metavar=("OLD_SLUG", "NEW_SLUG"),
        default=None,
        help="Non-interactive: replace OLD_SLUG with NEW_SLUG, zero prompts. Both are product slugs as printed "
        "by `cart`, `deals`, `favorites-deals` and `cart promos`.",
    )
    edit_group.add_argument(
        "--add",
        metavar="NEW_SLUG",
        default=None,
        help="Non-interactive: add NEW_SLUG as a new cart line (quantity 1, or --quantity), zero prompts, "
        "nothing removed. Errors instead of touching the cart if NEW_SLUG is already in it -- use --replace or "
        "reorder instead.",
    )
    edit_group.add_argument(
        "--qty",
        nargs=2,
        metavar=("SLUG", "NUM"),
        default=None,
        help="Non-interactive: set SLUG's existing cart line quantity to the absolute value NUM (a set, not a "
        "delta), zero prompts. NUM accepts a number, e.g. 0.5 for weighted products sold by kg. Errors instead "
        "of touching the cart if SLUG isn't already a line in it.",
    )
    edit_group.add_argument(
        "--remove",
        metavar="SLUG",
        default=None,
        help="Non-interactive: remove SLUG's cart line, zero prompts, nothing added back. Errors instead of "
        "touching the cart if SLUG isn't actually in it.",
    )
    edit_parser.add_argument(
        "--quantity",
        type=float,
        default=1,
        metavar="NUM",
        help="Quantity for --add (default: 1). Accepts a number, e.g. 0.5 for weighted products sold by kg. "
        "Only valid together with --add.",
    )
    cart_subparsers.add_parser(
        "promos",
        help="Show real promo alternatives for every item currently in your cart (read-only)",
        description="For each item currently in your cart, shows genuinely discounted similar products "
        "(Silpo's own similarity engine, not a name/category guess), ranked by discount size. Purely "
        "informational -- never swaps or modifies anything in your cart. An item with no discounted "
        "alternatives is reported as such, not as an error.",
    )
    clear_parser = cart_subparsers.add_parser(
        "clear",
        help="Empty your real cart (asks for confirmation)",
        description="Removes every line from your real Silpo cart via silpo_clear_shopping_cart. "
        "Asks for confirmation first unless --yes is passed; an already-empty cart reports it "
        "without any MCP mutation.",
    )
    clear_parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Non-interactive: skip the confirmation prompt and clear immediately.",
    )

    delivery_parser = subparsers.add_parser(
        "delivery",
        help="Explicitly set delivery address, delivery type, and timeslot",
        description="Explicitly set your delivery address, delivery type, and timeslot together, in one real "
        "update to your Silpo cart. Supports DeliveryHome, SelfPickup, and NovaPoshta.",
        epilog=_DELIVERY_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    delivery_parser.add_argument(
        "--keep-address",
        action="store_true",
        help="Reuse the delivery address and type already on your cart and only re-pick the "
        "timeslot. Use when a timeslot went stale (timeslot.not_found) but the address is fine.",
    )
    delivery_parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Non-interactive: auto-confirm the proposed address and auto-pick the first (nearest) "
        "option at every step -- delivery type, branch/office, and timeslot. With --keep-address, "
        "a one-shot roll of a stale timeslot to the nearest available slot.",
    )

    clear_context_parser = subparsers.add_parser(
        "clear-context",
        help="Wipe your local reorder history, substitution memory, and cached login",
        description="Wipe the local Reorder Log, Substitution Memory, and cached OAuth token after confirmation "
        "-- logs you out. No MCP calls, and your real Silpo cart is never touched.",
        epilog=_CLEAR_CONTEXT_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    clear_context_parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Non-interactive: skip the confirmation prompt and clear immediately.",
    )

    subparsers.add_parser(
        "coupons",
        help="List your active loyalty coupons (read-only)",
        description="List your active loyalty coupons with their buying condition, validity dates, and reward. "
        "Read-only -- makes no changes to your cart or account, and never cross-references coupons against "
        "your cart or search results.",
    )

    subparsers.add_parser(
        "favorites-deals",
        help="List your favorited products currently on discount (read-only)",
        description="Check your own favorites list for items currently discounted (oldPrice > price). "
        "Read-only -- no matching/heuristic, since it's already your own explicit list.",
    )

    deals_parser = subparsers.add_parser(
        "deals",
        help="Show the best current store-wide discounts (read-only)",
        description="Scan active promotion categories store-wide and show the biggest current discounts, "
        "independent of your cart. Read-only -- makes no changes to your cart or account.",
    )
    deals_parser.add_argument(
        "--limit",
        type=int,
        default=10,
        metavar="N",
        help="How many top deals to show, sorted by discount percentage descending. Default: 10.",
    )
    deals_parser.add_argument(
        "--category",
        default=None,
        metavar="NAME",
        help="Only show deals in this category, e.g. \"Овочі\". Matched by real category title "
        "(exact match preferred, else the shortest title containing it) -- errors clearly if nothing matches, "
        "rather than silently showing zero deals.",
    )
    deals_parser.add_argument(
        "--list-categories",
        action="store_true",
        help="List every real category title currently available, instead of showing deals -- read-only, "
        "fetches no deals. Use this to see what to pass to --category.",
    )

    search_parser = subparsers.add_parser(
        "search",
        help="Free-text product search in your delivery context (read-only)",
        description="Search products by name against your current branch/delivery context and print each "
        "hit with its slug -- the slug is what `cart edit --add/--replace` takes, and slugs cannot be "
        "derived from a product name. Read-only, never touches the cart.",
    )
    search_parser.add_argument("query", metavar="QUERY", help="Free-text product name to search for.")
    search_parser.add_argument(
        "--limit",
        type=int,
        default=10,
        metavar="N",
        help="How many top hits to show. Default: 10.",
    )

    favorites_parser = subparsers.add_parser(
        "favorites",
        help="List all your favorited products; `favorites add/remove` to manage",
        description="List every product on your explicit favorites list (unlike `favorites-deals`, "
        "which shows only the currently discounted subset). `favorites add SLUG` likes a product, "
        "`favorites remove SLUG` unlikes it. Slugs come from `search`/`cart`/`deals` output.",
    )
    favorites_subparsers = favorites_parser.add_subparsers(dest="favorites_command")
    favorites_add_parser = favorites_subparsers.add_parser("add", help="Like a product by slug")
    favorites_add_parser.add_argument("slug", metavar="SLUG", help="Product slug to add to favorites.")
    favorites_remove_parser = favorites_subparsers.add_parser("remove", help="Unlike a product by slug")
    favorites_remove_parser.add_argument("slug", metavar="SLUG", help="Product slug to remove from favorites.")

    orders_parser = subparsers.add_parser(
        "orders",
        help="List your recent online orders (read-only)",
        description="Show recent online orders (newest first): number, date, amount, item count. "
        "Same records `reorder --last` aggregates -- use this to pick a sensible --last value. "
        "With --offline, shows in-store receipts instead (branch context from your cart).",
    )
    orders_parser.add_argument(
        "--last",
        type=int,
        default=5,
        metavar="N",
        help="How many recent orders to show. Default: 5.",
    )
    orders_parser.add_argument(
        "--offline",
        action="store_true",
        help="Show in-store (offline) receipts instead of online orders.",
    )

    subparsers.add_parser(
        "loyalty",
        help="Bonus balance, promos, promo codes, certificates (read-only)",
        description="One loyalty snapshot: Балабонуси balance, personal promo selection state, "
        "your promo codes, and certificates with expiry. Read-only, never touches the cart.",
    )

    subparsers.add_parser(
        "update", help="Update the installed CLI",
        description="Update silpo-agent-cli using pipx, uv tool, or pip. "
        "For uvx, use 'uvx --refresh --from silpo-agent-cli silpo-agent'. "
        "Editable and custom-source installations must be updated from their original source.",
    )
    subparsers.add_parser(
        "login", help="Sign in to Silpo",
        description="Sign in through the browser, refresh an expired login, or reuse a valid login. "
        "The OAuth token is stored in ~/.silpo-agent/token.json with owner-only permissions.",
    )
    subparsers.add_parser(
        "logout", help="Remove the locally cached login",
        description="Delete the local OAuth token without removing reorder history or other local data. "
        "This does not revoke authorization on Silpo's servers; the next request will require login.",
    )

    args = parser.parse_args(argv)

    try:
        if args.command == "update":
            return update_cli(print_fn)

        if args.command == "login":
            auth_client = client or MCPClient(token_store=token_store)
            auth_client.authenticate()
            print_fn("Logged in to Silpo.")
            return 0

        if args.command == "logout":
            if client is not None and (token_store is None or getattr(client, "token_store", None) is token_store):
                client.logout()
            else:
                (token_store or TokenStore()).clear()
            print_fn("Logged out locally.")
            return 0

        if args.command is None:
            return _run_cart(client or MCPClient(), log_store or ReorderLogStore(), input_fn, print_fn)

        if args.command == "reorder":
            return _run_reorder(
                args.last,
                args.threshold,
                client or MCPClient(),
                log_store or ReorderLogStore(),
                budget=args.budget,
                optimize=args.optimize,
                yes=args.yes,
                print_fn=print_fn,
            )

        if args.command == "smart-cart":
            return _run_smart_cart(
                args.last,
                args.threshold,
                client or MCPClient(),
                log_store or ReorderLogStore(),
                yes=args.yes,
                print_fn=print_fn,
                people=args.people,
                basket_type=args.basket_type,
                budget=args.budget,
                fill_to=args.fill_to,
                no_reorder=args.no_reorder,
            )

        if args.command == "delivery":
            return _run_delivery(
                client or MCPClient(),
                log_store or ReorderLogStore(),
                input_fn,
                print_fn,
                keep_address=args.keep_address,
                yes=args.yes,
            )
        if args.command == "cart":
            if args.cart_command == "edit":
                if args.quantity != 1 and args.add is None:
                    print_fn("cart edit: --quantity is only valid together with --add")
                    return 1
                return _run_cart_edit(
                    client or MCPClient(),
                    log_store or ReorderLogStore(),
                    input_fn,
                    print_fn,
                    args.replace,
                    args.add,
                    args.quantity,
                    args.qty,
                    args.remove,
                )
            if args.cart_command == "promos":
                return _run_cart_promos(client or MCPClient(), log_store or ReorderLogStore(), input_fn, print_fn)
            if args.cart_command == "clear":
                return _run_cart_clear(
                    client or MCPClient(), log_store or ReorderLogStore(), input_fn, print_fn, yes=args.yes
                )
            if args.cart_command is None:
                return _run_cart(client or MCPClient(), log_store or ReorderLogStore(), input_fn, print_fn)
            cart_parser.print_help()
            return 0

        if args.command == "clear-context":
            return _run_clear_context(
                log_store or ReorderLogStore(), token_store or TokenStore(), input_fn, print_fn, yes=args.yes
            )

        if args.command == "coupons":
            return _run_coupons(client or MCPClient())

        if args.command == "favorites-deals":
            return _run_favorites_deals(client or MCPClient(), log_store or ReorderLogStore(), input_fn, print_fn)

        if args.command == "deals":
            if args.list_categories:
                return _run_deals_list_categories(
                    client or MCPClient(), log_store or ReorderLogStore(), input_fn, print_fn
                )
            return _run_deals(
                client or MCPClient(), args.limit, log_store or ReorderLogStore(), input_fn, print_fn, args.category
            )

        if args.command == "search":
            return _run_search(client or MCPClient(), log_store or ReorderLogStore(), args.query, args.limit, input_fn, print_fn)

        if args.command == "favorites":
            if args.favorites_command == "add":
                return _run_favorites_add(
                    client or MCPClient(), log_store or ReorderLogStore(), args.slug, input_fn, print_fn
                )
            if args.favorites_command == "remove":
                return _run_favorites_remove(
                    client or MCPClient(), log_store or ReorderLogStore(), args.slug, input_fn, print_fn
                )
            if args.favorites_command is None:
                return _run_favorites(client or MCPClient(), log_store or ReorderLogStore(), input_fn, print_fn)
            favorites_parser.print_help()
            return 0

        if args.command == "orders":
            return _run_orders(
                client or MCPClient(), log_store or ReorderLogStore(), args.last, offline=args.offline,
                input_fn=input_fn, print_fn=print_fn,
            )

        if args.command == "loyalty":
            return _run_loyalty(client or MCPClient(), print_fn)

        return 0
    except NonInteractivePromptError as exc:
        return _report_unanswerable_prompt(exc)
    except AuthError as exc:
        return _report_auth_error(exc)
    except MCPError as exc:
        return _report_mcp_error(exc)
    except (KeyboardInterrupt, EOFError):
        print_fn("Aborted.")
        return 1
    except BrokenPipeError:
        _silence_broken_pipe()
        return 0
    except OSError as exc:
        print(f"Error: network or local storage failure: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
