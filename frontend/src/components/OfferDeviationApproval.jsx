import { useState } from 'react';
import { approveOfferDeviation } from '../api';

export default function OfferDeviationApproval({ rfq, offer, isAdmin, onUpdated }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  if (!offer.deviations_to_approve?.length) return null;

  async function approve(dimension) {
    setBusy(true);
    setError('');
    try {
      await approveOfferDeviation(rfq.id, offer.id, dimension, offer.approval_snapshot);
      await onUpdated();
    } catch (err) {
      setError(err.message || 'Could not save this approval.');
    } finally {
      setBusy(false);
    }
  }

  return <section className="final-offer-review" aria-label="Offer terms needing buyer approval">
    <strong>Buyer approval needed</strong>
    {offer.deviations_to_approve.map(dimension => <div key={dimension}>
      <p>{dimension === 'quantity'
        ? `Requested ${rfq.quantity} units. Supplier offers ${offer.quantity}.`
        : `Requested within ${rfq.required_delivery_days} days. Supplier offers “${offer.delivery_time}”.`}</p>
      <button type="button" className="btn btn-secondary" disabled={!isAdmin || busy}
        onClick={() => approve(dimension)}>Approve {dimension} only</button>
    </div>)}
    <small>The agent will check the remaining terms before buying.</small>
    {error && <p role="alert">{error}</p>}
  </section>;
}
