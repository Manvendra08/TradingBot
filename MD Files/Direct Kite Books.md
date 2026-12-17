# Manage Direct Kite Positions

The first release supports **2–6 same-expiry NIFTY, BANKNIFTY or SENSEX option legs**. One confirmed book owns the entire broker inventory for that underlying in one product. Confirm only positions that belong to the same strategy. Futures, mixed products, multiple expiries and shared inventory stay under manual control.

## Confirm and monitor

Use the CLI on the bot host with its existing Kite session and SQLite database. Run it from the repository root after the application has applied the database migrations.

1. Keep `direct_kite_books_live_enabled` false. If manual positions should appear as candidates, enable **Manage Direct Kite Positions** so the position sync can track them. Keep the standalone exit approval list empty for positions being grouped.
2. Run `python manage_direct_kite_books.py candidates` to find the adopted trade IDs.
3. Preview the exact contracts, product, units, entry premiums and combined expiry payoff. Use the intended maximum loss trigger in rupees.

   ```powershell
   python manage_direct_kite_books.py preview 101 102 --stop-rupees 2500
   ```

4. Confirm the same IDs and stop using the fingerprint from that preview. The CLI checks ownership again and rejects a changed fingerprint.

   ```powershell
   python manage_direct_kite_books.py confirm 101 102 --stop-rupees 2500 --fingerprint <fingerprint>
   ```

5. Run `list` to find the book ID, `show 1` to inspect the book and its last decision, or `evaluate 1` for a fresh read-only broker evaluation. Update the example IDs to match your records.

Gross payoff uses exact units at each strike and both expiration tails. Open-book P&L uses fresh Kite depth for the full exit quantity and estimates charges. Credit targets use net credit, capped at attainable profit where known. Debit targets use finite maximum profit. The evaluator uses confirmation time for book age. Scheduled scans supply regime, delta and event context when available. AI advice has no automatic submission path in this release. [Kite quote and depth documentation](https://kite.trade/docs/connect/v3/market-quotes/#retrieving-full-market-quotes)

## Live execution and recovery

Live exit requires the book to have been previewed and confirmed with `--allow-live`, the separate runtime gate `direct_kite_books_live_enabled: true`, normal broker authorization and decision matrix enforcement. Only covered options books can be approved for live exits. The approval expires at the end of the IST calendar day. Review the broker inventory and use `renew-live BOOK_ID --confirm-book-id BOOK_ID` to approve a later session. Kite order history covers the current trading day. [Kite order history](https://kite.trade/docs/connect/v3/orders/#retrieving-orders)

Book members are excluded from standalone exits and position reconciliation. The bot blocks new live entries on the confirmed underlying while the book is active. Avoid manual trades and working orders on a live-approved underlying while the bot owns its exit.

Configured price, size, product and account checks apply on each submission. BUY-to-close short legs run first. Orders use immediate-or-cancel validity. A missing or partial short fill holds every remaining leg. The bot saves the intent tag before sending an order, then verifies the exact filled order before touching a hedge.

Use `show BOOK_ID` to inspect the tag, broker order ID and verified fill. `unwind BOOK_ID --confirm-book-id BOOK_ID` applies the same live gates and resumes verified exits. A terminal partial or an unverified tag stays pending for operator review, with no replacement order. After the operator closes the remaining exposure at Kite, `reconcile-flat BOOK_ID --confirm-book-id BOOK_ID` checks the account, inventory and outstanding orders. An empty broker snapshot requires further review. Fills without broker confirmation carry no attributed exit price or P&L.

P10 treats a covered, confirmed open book as a Friday carry exemption when a recent broker-verified evaluation says to hold. Account-wide automated emergency flat pauses for operator review while a confirmed book is open or pending. The explicit interactive account emergency remains independent.
