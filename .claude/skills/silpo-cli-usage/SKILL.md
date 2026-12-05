---
name: silpo-cli-usage
description: Use the silpo-agent CLI to inspect or manage a Silpo grocery cart, products, delivery, favorites, orders, deals, loyalty, or account login. Use for requests to shop or inspect the user's Silpo account, not for developing the CLI itself.
---

# Silpo CLI

Use `silpo-agent` on PATH. In the source checkout, `uv run silpo-agent` uses the current project code. Check `silpo-agent --help` and the relevant subcommand's `--help` for current flags. The CLI manages the real Silpo account and cart; it cannot place an order or pay.

## Choose the operation

- View cart: `silpo-agent cart`. Product validation messages identify affected items. Report address, delivery type, timeslot, items and payable total when relevant.
- Find products: `silpo-agent search "QUERY"`; get exact slugs from CLI output, never invent them. `deals --list-categories`, `deals --category NAME`, `favorites-deals`, and `cart promos` find offers. Category matching can be fuzzy: inspect the matched category.
- Cart changes: `cart edit --add SLUG [--quantity N]`, `--replace OLD NEW`, `--qty SLUG N` (absolute quantity, not a delta), or `--remove SLUG`. Fractional quantities are allowed. `cart clear --yes` empties the whole cart. Only make changes the user requested.
- Repeat usual purchases: `reorder --last N --threshold T [--budget UAH] [--optimize promos]`. Choose `--last` and `--threshold` based on the user's preferences and available history; state any defaults used. The threshold is the minimum share of the last N online orders. Budget includes existing cart items. `--optimize promos` applies bonuses, so use it when requested.
- `smart-cart` additionally proposes discounted favorites and category top-ups; `--people`, `--basket-type`, `--budget`, and `--fill-to` affect selection. Use only when this broader basket matches the request. `--no-reorder` skips order history.
- `orders [--last N] [--offline]`, `favorites`, `coupons`, and `loyalty` inspect account data; `favorites add/remove SLUG` changes favorites. `delivery` changes delivery settings; `--keep-address` retains the current address and delivery type.
- `login` starts a fresh browser login. `logout` removes the local token but preserves history and does not revoke server authorization. `update` updates supported installations; custom-source installs require their original source. `clear-context` deletes local history and substitution memory as well as the token: use it only when the user explicitly requests that reset.

## Interaction and reporting

Inspect the real cart before cart mutations when its contents or delivery context affect the request. Avoid unnecessary unrelated requests. Commands may prompt; use an interactive terminal when the user needs to choose. `--yes` automatically accepts default address, timeslot, substitution, and other choices; on `smart-cart` it also accepts proposed top-ups. Use it only when those automatic choices are consistent with the user's instructions. If a prompt cannot be answered without guessing, stop and ask.

## Use purchase history to build a basket

When the user asks for their usual or family basket, inspect the contents of recent orders, not just their summary counts. Use the last 20 online orders as a starting point when available. Compare the number of lines per order and the typical purchased quantities with the current basket; don't present an arbitrary small selection as a complete usual basket. Mention the time period or sample size and when no household duration is known. Ask for budget or number of days when necessary, while carrying out useful read-only work.

Count frequency once per order. Compute typical quantities only over orders containing the product; retain actual units and account for current ordering steps. Group equivalent products where justified, but distinguish the exact SKU from an alternative; the presence of a similar item can satisfy the category without implying it is the exact historical SKU. Deduplicate items already in the cart. Respect exclusions, existing household stock, specific quantities, brand preferences and the user's latest corrections throughout the task. Never assume a product is absent at home just because it is absent from the cart.

If the user asks for all candidates, do not silently truncate the list or apply an undisclosed frequency threshold: state the cutoff, show the complete matching list, and include less-frequent purchases when requested. Distinguish historical prices and frequency from current price and stock. A history summary is not a guarantee of availability.

Check the running payable total, including delivery and existing items, against any budget before additions. A subsequent explicit request to add particular items may exceed the earlier budget; disclose the impact and report the actual total. For unavailable exact products, show an equivalent only when clearly identified and obtain the user's choice when the substitution matters. Do not automatically add alcohol or make other choices beyond the user's request.

## Price checks

Use current search results for the user's delivery context, and compare the same product or an explicitly identified alternative. Compare weight, pack size, grade and fat content, with price per kg, litre or 100 g when verified. Do not infer pack size from a missing field. Show current price, previous price and savings where available; separate historical prices from live offers. Cross-store comparisons need the relevant city, timestamp, stock and delivery costs; flag uncertain or stale matches. Avoid claiming that a search covers every candidate unless it actually does.

## API changes and verification

If the CLI fails because a Silpo tool was renamed or its schema changed, do not repeat the failed mutation blindly. Inspect the live MCP `tools/list` schema and current cart, then use the documented current operation only within the user's authorization. Current servers may expose separate `silpo_add_cart_products`, `silpo_update_cart_products` and `silpo_remove_cart_products`; updates and removals use the cart line's `id`, not its `productId`. The add API may accept a request without guaranteeing all products are in the cart: re-read the cart and validate actual quantities and total after mutations. Respect rate limits and avoid duplicate additions on retries. Report any remaining CLI incompatibility rather than implying it was fixed.

Never expose OAuth tokens, callback URLs, authorization codes, or their file contents in chat or logs. Tokens are stored in `~/.silpo-agent/token.json`, not Keychain. If browser login is needed, tell the user to complete it and return to the terminal; do not claim success until the CLI reports it. If it fails, request the error text without credentials.

Report actual results, substitutions, failures, budget and delivery details when applicable; do not claim checkout or payment. For past reorder questions consult the local reorder log rather than guessing; do not print the token file. If every product is reported unavailable, describe the result rather than assuming stock status and inspect CLI diagnostics.
