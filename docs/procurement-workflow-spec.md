# Procurement workflow build spec

The Hatim test needed manual work to record quotes, get a price counter through, and reconcile a WhatsApp send. Build and verify the following changes in order. Each step should be testable through the same entry points the agent and buyer use.

## 1. Record supplier replies

- Save the full supplier message. For every reply, give the quote reader recent chat verbatim, a short summary of older chat, and the exact saved messages behind relevant offers and questions. Load original wording when it affects a quote or purchase, including after an agent session resets.
- Record each answer as soon as the app can verify the supplier, the buying request, and the terms stated. Record unavailable products as such and leave unstated terms unknown. Each verified offer can move to buyer review or qualify for automatic acceptance independently.
- Ask only about lines that remain unclear. A comparable last paid price can guide the question. Use the supplier's confirmation to establish the match. A short answer can resolve an open question when the chat makes its meaning clear and the app has evidence that the question was sent, or the answer directly references it.
- A later message can clarify one line and revise a different offer. Save a revision for an open offer. Preserve an already accepted agreement and alert the buyer to the proposed change.
- Prepare one follow-up that acknowledges saved answers, confirms purchases already recorded, and asks about unclear lines. Resume unfinished work after a restart. Replaying an inbound message must avoid duplicate quotes, purchases, and follow-ups.
- Close an unclear line as “No clarification received” when its quote window ends. Keep a late answer and bring it to the buyer for a decision. Other quotes and purchases stay on record.

**First test.** Replay Hatim's ordinary numbered reply against the saved invitation. Expect unavailable panel lights, floodlights at AED 26 each with “after four days” preserved, and two fans at AED 105 each with delivery unknown. Then make the fan reference ambiguous. Expect the other two records immediately, one targeted question, and one fan record after clarification. Repeat the original input and simulate a restart after quote recording to check for duplicates.

## 2. Apply the buying rules

- Permit price-only counters for verified products within the buyer's negotiating authority. Before accepting, verify the current price, quantity, delivery terms, and buyer authority. Recheck them when recording the purchase.
- Save separate quantity and delivery approval switches on each RFQ. Both default on. Meeting the original request clears that condition. For a deviation inside its safe range, ask the buyer when the corresponding switch is on. Outside the safe range, always ask. Approval covers the exact current offer and that term only.
- Route quantity shortfalls that need approval to the buyer by product. Show the requested and available quantities. Let the buyer approve the exact partial offer, decline it, or give new instructions. A change to approved terms before purchase requires a new decision for that product.
- Preserve the supplier's wording. Use the agreed convention that “after four days” means day five for a deadline check. Ask for a date if the supplier leaves the timing open, such as “sometime after four days.”
- Treat the target as the price to aim for. Buying above it requires explicit authority. When an offer is already below target, allow one extra savings ask at about 5% below the supplier's price by default, with a buyer override. If the supplier holds, the app may accept the original price if the offer is still available and all buying rules are met.
- Allow one meaningful extra counter after a supplier says “final,” within the buyer's limits. The below-target savings ask also counts as that extra counter if the offer is already final. Stop if the supplier asks to end negotiation. If the supplier holds or leaves the last counter unanswered, show the buyer the last stated offer and what happened.
- Show the buyer the current offer, the last counter, and every reason the offer needs review. Let the buyer approve, decline, or give instructions in their own words. A clear instruction identifying an exact current offer can authorize its purchase. Ask if the intended action or offer is unclear.
- A buyer can authorize a purchase if the supplier agrees to stated conditions. Save those conditions before negotiating and verify all of them at acceptance. Permission applies to that supplier and buying request, expires when the quote window closes, and can be replaced or canceled by a newer instruction.

**Tests.** Check price-only negotiation, an AED 24 offer against an AED 25 target, the single extra counter after “final,” an 8-of-10 quantity review, the day-five delivery convention, and a conditional purchase whose terms change or permission expires. Check that a buyer can approve two products and decline a third independently.

## 3. Track WhatsApp sends

- Use one saved message record for approval, sending, receipts, and retries. Keep each attempt under that record. A combined message appears under every verified buying request it addresses, with one shared send status and the action shown for each product.
- Show “Delivery unconfirmed” when the app cannot establish the outcome. A matching receipt marks the message “Sent.” A late error stays in the history and cannot overwrite a confirmed send. Make the status change indivisible so receipt and error updates cannot race past each other.
- Let the buyer check WhatsApp and choose “Mark as sent” or “Resend once.” Record who acted and when. Recheck for a receipt and confirm the message is still valid before resending. A buyer confirmation clears pending retry work, and a later WhatsApp receipt updates the same message.
- Retry a counter or clarification automatically once only when the app can verify the previous attempt failed and the message still applies. Skip an obsolete retry and record why. Bring an unresolved purchase confirmation to the buyer while keeping the purchase on record. Resending a purchase confirmation sends a notice for the existing purchase.

**Tests.** Apply a receipt and late error in either order. Verify one confirmed send. Check manual confirmation, a buyer-requested resend, an obsolete counter, and a single combined message visible under several buying requests.

## Build order and checks

Start with the Step 1 test through the existing supplier-reply entry point. Use saved test messages, a controlled model response where needed, and a test delivery adapter. Reuse the existing quote, buyer review, and delivery tests as the work moves through Steps 2 and 3. Keep database enforcement of ownership and buyer authority. Any required schema change follows the repo's migration process.

The first change is limited to supplier reply intake. Buying-rule changes and the WhatsApp tracking redesign follow as separate changes. The spec records the agreed behavior and does not change the app.
