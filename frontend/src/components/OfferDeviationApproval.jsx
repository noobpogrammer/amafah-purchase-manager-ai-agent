import { useState } from 'react';
import { approveOfferDeviation } from '../api';

export default function OfferDeviationApproval({ rfq, offer, isAdmin, onUpdated }) {
  const [busy, setBusy] = useState(false);
  const [instruction, setInstruction] = useState('');
  const [editing, setEditing] = useState(false);
  const [receipt, setReceipt] = useState('');
  const [error, setError] = useState('');
  if (!offer.deviations_to_approve?.length) return null;

  async function decide(dimension, action = 'approve') {
    setBusy(true);
    setError('');
    try {
      await approveOfferDeviation(rfq.id, offer.id, dimension, offer.approval_snapshot, action, instruction);
      if (action === 'instruct') { setReceipt('Buyer instructions queued.'); setEditing(false); }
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
        ? `${rfq.quantity == null ? "Outside the quantity range." : `Requested ${rfq.quantity} units.`} Supplier offers ${offer.quantity}.`
        : `${rfq.required_delivery_days == null ? "Outside the delivery range." : `Requested within ${rfq.required_delivery_days} days.`} Supplier offers “${offer.delivery_time}”.`}</p>
      <button type="button" className="btn btn-secondary" disabled={!isAdmin || busy}
        onClick={() => decide(dimension)}>Approve {dimension} only</button>
    </div>)}
    <div className="final-offer-actions">
      <button type="button" className="btn btn-secondary" disabled={!isAdmin || busy} onClick={() => decide(null, 'decline')}>Decline offer</button>
      <button type="button" className="btn btn-secondary" disabled={!isAdmin || busy} onClick={() => setEditing(!editing)}>Give instructions</button>
    </div>
    {editing && <label>Instructions for this offer
      <textarea value={instruction} maxLength={2000} onChange={event => setInstruction(event.target.value)} />
      <button type="button" className="btn btn-secondary" disabled={busy || !instruction.trim()} onClick={() => decide(null, 'instruct')}>Save instructions</button>
    </label>}
    {receipt && <p role="status">{receipt}</p>}
    <small>The agent will check the remaining terms before buying.</small>
    {error && <p role="alert">{error}</p>}
  </section>;
}
