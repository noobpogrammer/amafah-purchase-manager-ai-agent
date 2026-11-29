import React, { useState } from 'react';
import { decideBuyerFinalOffer } from '../api';

export default function FinalOfferReview({ review, rfqId, target, maxPrice, requestedQuantity, isAdmin, onUpdated }) {
  const [counter, setCounter] = useState(target ?? '');
  const [showCounter, setShowCounter] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [receipt, setReceipt] = useState('');
  if (!review) return null;
  const offer = review.offer_snapshot;
  const statedDelivery = offer.delivery_term?.text || offer.delivery_time;
  const quantityReview = review.review_kind === 'quantity';
  const pending = review.status === 'pending' && !receipt;
  const decide = async (decision) => {
    if (busy) return;
    setBusy(true); setError('');
    try {
      await decideBuyerFinalOffer(rfqId, review.id, decision, decision === 'negotiate' && counter !== '' ? Number(counter) : null);
      setReceipt(decision === 'accept' ? 'Acceptance instruction queued. Confirmation is not sent yet.' : decision === 'partial' ? 'Partial quantity approved for discussion. Price and delivery still need to meet your limits.' : decision === 'decline' ? 'Decline instruction queued.' : 'Negotiation instruction queued. Your current offer has not been accepted.');
      onUpdated?.();
    } catch (err) { setError(err.message || 'Could not save your decision.'); }
    finally { setBusy(false); }
  };
  return <section className="final-offer-review" aria-label="Buyer final offer review">
    <div className="final-offer-heading"><strong>{quantityReview ? "Supplier offers a different quantity" : "Supplier’s final offer"}</strong><span className="badge badge-warning">{pending ? 'Your decision needed' : review.status === 'completed' ? 'Offer accepted' : review.status === 'stale' ? 'Offer changed' : 'Decision recorded'}</span></div>
    <p>AED {offer.price} per unit · {offer.quantity == null ? 'Quantity unconfirmed' : `${offer.quantity} units`} · {statedDelivery || (offer.resolved_delivery_days == null ? 'Delivery unconfirmed' : `${offer.resolved_delivery_days} days`)}</p>
    <p className="final-offer-help">{target != null ? `Your target is AED ${target}. ` : ''}{quantityReview ? `You requested ${requestedQuantity ?? 'more'} units. Should the agent consider the ${offer.quantity} available pieces? This does not accept the price or confirm a purchase.` : 'Should the agent accept this quote or negotiate again?'}</p>
    {pending && <>
      {offer.delivery_term?.relation === 'after' && <p className="final-offer-help">{offer.delivery_term.unit === 'calendar_days' ? `For your deadline, “${statedDelivery}” counts as day ${offer.delivery_term.days + 1}.` : `Supplier stated “${statedDelivery}” in business days.`}</p>}
      {review.acceptance_blocker && <p role="note">{review.acceptance_blocker}</p>}
      <div className="final-offer-actions">
        {quantityReview ? <button className="btn btn-primary" disabled={!isAdmin || busy} onClick={() => decide('partial')}>Consider {offer.quantity} pieces</button> : <button className="btn btn-primary" disabled={!isAdmin || busy || Boolean(review.acceptance_blocker) || offer.quantity == null || offer.resolved_delivery_days == null || maxPrice == null || Number(offer.price) > Number(maxPrice)} onClick={() => decide('accept')}>{busy ? 'Saving…' : `Accept AED ${offer.price}`}</button>}
        <button className="btn btn-secondary" disabled={!isAdmin || busy} onClick={() => setShowCounter(!showCounter)}>{quantityReview ? "Request full quantity / negotiate" : "Negotiate again"}</button>
        <button className="btn btn-secondary" disabled={!isAdmin || busy} onClick={() => decide('decline')}>Decline offer</button>
      </div>
      {showCounter && <form className="final-offer-counter" onSubmit={(event) => { event.preventDefault(); decide('negotiate'); }}>
        <label htmlFor={`counter-${review.id}`}>Ask for a unit price (AED)</label>
        <div className="final-offer-counter-controls"><input id={`counter-${review.id}`} type="number" inputMode="decimal" step="0.01" min="0.01" max={Number(offer.price) - 0.01} value={counter} onChange={event => setCounter(event.target.value)} placeholder="Use the agent’s strategy" />
          <button className="btn btn-secondary" disabled={busy || (counter !== '' && (!Number.isFinite(Number(counter)) || Number(counter) <= 0 || Number(counter) >= Number(offer.price)))} type="submit">Send negotiation instruction</button></div>
        <small>Leave empty to let the agent negotiate toward your target. No acceptance is authorized.</small>
      </form>}
      {(maxPrice == null || Number(offer.price) > Number(maxPrice)) && <small>This offer is outside the current price limit. Negotiate again; acceptance is unavailable.</small>}
      {!isAdmin && <small>A buyer administrator must approve this decision.</small>}
    </>}
    {(receipt || review.job_error) && <p role="status">{receipt || review.job_error}</p>}
    {!pending && !receipt && <p role="status">{review.status === 'completed' ? 'Acceptance saved. Check conversation tracking for supplier confirmation.' : review.status === 'stale' ? 'The offer changed. Review the latest quotation.' : `${review.decision === 'accept' ? 'Acceptance' : review.decision === 'partial' ? 'Partial supply discussion' : review.decision === 'decline' ? 'Decline' : 'Negotiation'} instruction: ${review.job_state || 'queued'}.`}</p>}
    {error && <p role="alert" className="final-offer-error">{error}</p>}
  </section>;
}
