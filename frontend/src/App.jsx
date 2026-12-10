import { useState } from "react";

const API_BASE = import.meta.env.VITE_API_BASE || "http://localhost:8000";

function luhnValid(raw) {
  const digits = raw.replace(/[\s-]/g, "");
  if (!/^\d{12,19}$/.test(digits)) return false;
  let sum = 0;
  const parity = digits.length % 2;
  for (let i = 0; i < digits.length; i++) {
    let d = Number(digits[i]);
    if (i % 2 === parity) {
      d *= 2;
      if (d > 9) d -= 9;
    }
    sum += d;
  }
  return sum % 10 === 0;
}

function parseExpiry(mmYy) {
  const match = /^(\d{2})\/(\d{2})$/.exec(mmYy.trim());
  if (!match) return null;
  const month = Number(match[1]);
  const year = 2000 + Number(match[2]);
  if (month < 1 || month > 12) return null;
  return { month, year };
}

export default function App() {
  const [method, setMethod] = useState("UPI");
  const [merchantId, setMerchantId] = useState("merchant_demo");
  const [customerRef, setCustomerRef] = useState("cust_101");
  const [amountRupees, setAmountRupees] = useState("499.00");

  // Method fields
  const [vpa, setVpa] = useState("arshad@okaxis");
  const [cardNumber, setCardNumber] = useState("4111 1111 1111 1111");
  const [cardExpiry, setCardExpiry] = useState("12/30");
  const [cvv, setCvv] = useState("123");
  const [walletId, setWalletId] = useState("wallet_demo");

  // Idempotency key: created once per payment attempt; reused on retry of same failed/network-errored payment
  const [idempotencyKey, setIdempotencyKey] = useState(() => crypto.randomUUID());
  const [submitting, setSubmitting] = useState(false);
  const [touched, setTouched] = useState({});
  const [paymentResult, setPaymentResult] = useState(null);
  const [statusNotice, setStatusNotice] = useState(null);
  const [gatewayHealth, setGatewayHealth] = useState([]);

  function markTouched(field) {
    setTouched((prev) => ({ ...prev, [field]: true }));
  }

  function validateForm() {
    const errors = {};
    const rupeesNum = Number(amountRupees);
    if (!Number.isFinite(rupeesNum) || rupeesNum <= 0) {
      errors.amountRupees = "Enter a valid amount greater than ₹0.";
    }
    if (!customerRef.trim()) {
      errors.customerRef = "Customer reference is required.";
    }
    if (method === "UPI") {
      if (!/^[a-zA-Z0-9._-]{2,64}@[a-zA-Z0-9]{2,32}$/.test(vpa.trim())) {
        errors.vpa = "Enter a valid UPI ID (example: name@okaxis).";
      }
    } else if (method === "CARD") {
      if (!luhnValid(cardNumber)) {
        errors.cardNumber = "Enter a valid test card number (Luhn check failed).";
      }
      const parsed = parseExpiry(cardExpiry);
      if (!parsed) {
        errors.cardExpiry = "Use MM/YY format.";
      } else {
        const now = new Date();
        const curYm = now.getUTCFullYear() * 100 + (now.getUTCMonth() + 1);
        if (parsed.year * 100 + parsed.month < curYm) {
          errors.cardExpiry = "Card is expired.";
        }
      }
      if (!/^\d{3,4}$/.test(cvv.trim())) {
        errors.cvv = "CVV must be 3 or 4 digits.";
      }
    } else if (method === "WALLET") {
      if (!/^[a-zA-Z0-9._-]{3,64}$/.test(walletId.trim())) {
        errors.walletId = "Enter a valid wallet ID (at least 3 characters).";
      }
    }
    return errors;
  }

  const errors = validateForm();

  async function refreshGatewayHealth() {
    try {
      const resp = await fetch(`${API_BASE}/v1/gateways/health`);
      if (resp.ok) {
        setGatewayHealth(await resp.json());
      }
    } catch {
      // Ignore background health fetch error
    }
  }

  async function submitPayment(keyToUse) {
    setTouched({
      amountRupees: true,
      customerRef: true,
      vpa: true,
      cardNumber: true,
      cardExpiry: true,
      cvv: true,
      walletId: true,
    });

    const currentErrors = validateForm();
    if (Object.keys(currentErrors).length > 0) {
      setStatusNotice({ type: "failed", text: "Please fix the highlighted form errors." });
      return;
    }

    const amountMinor = Math.round(Number(amountRupees) * 100);
    const payload = {
      amount_minor: amountMinor,
      currency: "INR",
      method,
      customer_ref: customerRef.trim(),
    };
    if (method === "UPI") {
      payload.vpa = vpa.trim();
    } else if (method === "CARD") {
      const exp = parseExpiry(cardExpiry);
      payload.card_number = cardNumber.replace(/[\s-]/g, "");
      payload.exp_month = exp.month;
      payload.exp_year = exp.year;
      payload.cvv = cvv.trim();
    } else {
      payload.wallet_id = walletId.trim();
    }

    setSubmitting(true);
    setStatusNotice(null);

    try {
      const resp = await fetch(`${API_BASE}/v1/payments`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Merchant-Id": merchantId.trim() || "merchant_demo",
          "Idempotency-Key": keyToUse,
        },
        body: JSON.stringify(payload),
      });

      const data = await resp.json();

      if (resp.status === 409) {
        const pid = data?.detail?.payment_id;
        setStatusNotice({
          type: "warn",
          text: `Payment request is already in progress (Payment ID: ${pid}). Click "Retry (Same Key)" or check status.`,
        });
        return;
      }

      if (!resp.ok) {
        const msg = data?.detail?.message || data?.detail || `Request failed (${resp.status})`;
        setStatusNotice({ type: "failed", text: String(msg) });
        return;
      }

      setPaymentResult(data);
      setStatusNotice({
        type: data.status === "SUCCESS" ? "success" : "failed",
        text:
          data.status === "SUCCESS"
            ? `Payment succeeded via ${data.gateway}`
            : `Payment failed (${data.failure_code || "UNKNOWN_ERROR"})`,
      });
      await refreshGatewayHealth();
    } catch (err) {
      setStatusNotice({
        type: "warn",
        text: `Network error: ${err?.message || "Could not reach backend"}. Retry will reuse the same Idempotency-Key.`,
      });
    } finally {
      setSubmitting(false);
    }
  }

  function handleFormSubmit(e) {
    e.preventDefault();
    if (submitting) return;
    submitPayment(idempotencyKey);
  }

  function handleRetrySameKey() {
    if (submitting) return;
    submitPayment(idempotencyKey);
  }

  function handleNewPayment() {
    setIdempotencyKey(crypto.randomUUID());
    setPaymentResult(null);
    setStatusNotice(null);
  }

  return (
    <main className="page">
      <header className="header">
        <h1>Mini Payment Orchestrator</h1>
        <p>Unified checkout across UPI, Card, and Wallet with idempotency and smart gateway routing.</p>
      </header>

      <div aria-live="polite" className="visually-hidden">
        {statusNotice ? statusNotice.text : ""}
      </div>

      <div className="grid">
        <section className="card" aria-labelledby="checkout-heading">
          <h2 id="checkout-heading">Checkout</h2>

          <div className="method-tabs" role="group" aria-label="Payment method">
            {["UPI", "CARD", "WALLET"].map((m) => (
              <button
                key={m}
                type="button"
                className="tab-btn"
                aria-pressed={method === m}
                onClick={() => {
                  setMethod(m);
                  setStatusNotice(null);
                }}
              >
                {m}
              </button>
            ))}
          </div>

          <form onSubmit={handleFormSubmit} noValidate>
            <div className="row-2">
              <div className="field">
                <label htmlFor="amount-inr">Amount (INR ₹)</label>
                <input
                  id="amount-inr"
                  name="amount"
                  type="text"
                  inputMode="decimal"
                  required
                  value={amountRupees}
                  onChange={(e) => setAmountRupees(e.target.value)}
                  onBlur={() => markTouched("amountRupees")}
                  aria-invalid={touched.amountRupees && errors.amountRupees ? "true" : "false"}
                  aria-describedby={touched.amountRupees && errors.amountRupees ? "amount-err" : undefined}
                />
                {touched.amountRupees && errors.amountRupees && (
                  <span id="amount-err" className="error-msg">
                    {errors.amountRupees}
                  </span>
                )}
              </div>

              <div className="field">
                <label htmlFor="customer-ref">Customer Ref</label>
                <input
                  id="customer-ref"
                  name="customerRef"
                  type="text"
                  required
                  value={customerRef}
                  onChange={(e) => setCustomerRef(e.target.value)}
                  onBlur={() => markTouched("customerRef")}
                  aria-invalid={touched.customerRef && errors.customerRef ? "true" : "false"}
                  aria-describedby={touched.customerRef && errors.customerRef ? "cust-err" : undefined}
                />
                {touched.customerRef && errors.customerRef && (
                  <span id="cust-err" className="error-msg">
                    {errors.customerRef}
                  </span>
                )}
              </div>
            </div>

            <div className="field">
              <label htmlFor="merchant-id">Merchant ID</label>
              <input
                id="merchant-id"
                name="merchantId"
                type="text"
                value={merchantId}
                onChange={(e) => setMerchantId(e.target.value)}
              />
            </div>

            {method === "UPI" && (
              <div className="field">
                <label htmlFor="upi-vpa">UPI ID (VPA)</label>
                <span id="vpa-hint" className="hint">
                  Format: name@bankhandle (e.g. arshad@okaxis)
                </span>
                <input
                  id="upi-vpa"
                  name="vpa"
                  type="text"
                  required
                  value={vpa}
                  onChange={(e) => setVpa(e.target.value)}
                  onBlur={() => markTouched("vpa")}
                  aria-invalid={touched.vpa && errors.vpa ? "true" : "false"}
                  aria-describedby={touched.vpa && errors.vpa ? "vpa-hint vpa-err" : "vpa-hint"}
                />
                {touched.vpa && errors.vpa && (
                  <span id="vpa-err" className="error-msg">
                    {errors.vpa}
                  </span>
                )}
              </div>
            )}

            {method === "CARD" && (
              <>
                <div className="field">
                  <label htmlFor="cc-number">Test Card Number</label>
                  <span id="cc-hint" className="hint">
                    Simulator only — use test cards like 4111 1111 1111 1111
                  </span>
                  <input
                    id="cc-number"
                    name="cc-number"
                    type="text"
                    autocomplete="cc-number"
                    inputMode="numeric"
                    required
                    value={cardNumber}
                    onChange={(e) => setCardNumber(e.target.value)}
                    onBlur={() => markTouched("cardNumber")}
                    aria-invalid={touched.cardNumber && errors.cardNumber ? "true" : "false"}
                    aria-describedby={touched.cardNumber && errors.cardNumber ? "cc-hint cc-err" : "cc-hint"}
                  />
                  {touched.cardNumber && errors.cardNumber && (
                    <span id="cc-err" className="error-msg">
                      {errors.cardNumber}
                    </span>
                  )}
                </div>

                <div className="row-2">
                  <div className="field">
                    <label htmlFor="cc-exp">Expiry</label>
                    <span id="exp-hint" className="hint">
                      Format: MM/YY
                    </span>
                    <input
                      id="cc-exp"
                      name="cc-exp"
                      type="text"
                      autocomplete="cc-exp"
                      maxLength={5}
                      required
                      value={cardExpiry}
                      onChange={(e) => setCardExpiry(e.target.value)}
                      onBlur={() => markTouched("cardExpiry")}
                      aria-invalid={touched.cardExpiry && errors.cardExpiry ? "true" : "false"}
                      aria-describedby={
                        touched.cardExpiry && errors.cardExpiry ? "exp-hint exp-err" : "exp-hint"
                      }
                    />
                    {touched.cardExpiry && errors.cardExpiry && (
                      <span id="exp-err" className="error-msg">
                        {errors.cardExpiry}
                      </span>
                    )}
                  </div>

                  <div className="field">
                    <label htmlFor="cc-csc">CVV</label>
                    <span id="cvv-hint" className="hint">
                      3 or 4 digits (never stored)
                    </span>
                    <input
                      id="cc-csc"
                      name="cc-csc"
                      type="text"
                      autocomplete="cc-csc"
                      inputMode="numeric"
                      maxLength={4}
                      required
                      value={cvv}
                      onChange={(e) => setCvv(e.target.value)}
                      onBlur={() => markTouched("cvv")}
                      aria-invalid={touched.cvv && errors.cvv ? "true" : "false"}
                      aria-describedby={touched.cvv && errors.cvv ? "cvv-hint cvv-err" : "cvv-hint"}
                    />
                    {touched.cvv && errors.cvv && (
                      <span id="cvv-err" className="error-msg">
                        {errors.cvv}
                      </span>
                    )}
                  </div>
                </div>
              </>
            )}

            {method === "WALLET" && (
              <div className="field">
                <label htmlFor="wallet-id">Wallet ID</label>
                <span id="wallet-hint" className="hint">
                  Try wallet_demo (₹50,000) or wallet_low (₹10)
                </span>
                <input
                  id="wallet-id"
                  name="walletId"
                  type="text"
                  required
                  value={walletId}
                  onChange={(e) => setWalletId(e.target.value)}
                  onBlur={() => markTouched("walletId")}
                  aria-invalid={touched.walletId && errors.walletId ? "true" : "false"}
                  aria-describedby={
                    touched.walletId && errors.walletId ? "wallet-hint wallet-err" : "wallet-hint"
                  }
                />
                {touched.walletId && errors.walletId && (
                  <span id="wallet-err" className="error-msg">
                    {errors.walletId}
                  </span>
                )}
              </div>
            )}

            <div className="idem-bar">
              <span>
                Idempotency-Key: <code>{idempotencyKey}</code>
              </span>
            </div>

            <div className="actions">
              <button type="submit" className="btn-primary" disabled={submitting}>
                {submitting ? "Processing..." : `Pay ₹${amountRupees || "0"}`}
              </button>
              <button
                type="button"
                className="btn-secondary"
                disabled={submitting}
                onClick={handleRetrySameKey}
                title="Reuses the exact same Idempotency-Key to prevent duplicate charges"
              >
                Retry (Same Key)
              </button>
              <button
                type="button"
                className="btn-secondary"
                disabled={submitting}
                onClick={handleNewPayment}
              >
                New Payment
              </button>
            </div>
          </form>
        </section>

        <section className="card" aria-labelledby="details-heading">
          <h2 id="details-heading">Payment Details</h2>

          {statusNotice && (
            <div className={`banner ${statusNotice.type}`} role="status">
              {statusNotice.text}
            </div>
          )}

          {paymentResult ? (
            <>
              <dl className="kv">
                <dt>Payment ID</dt>
                <dd>{paymentResult.id}</dd>
                <dt>Status</dt>
                <dd>{paymentResult.status}</dd>
                <dt>Amount</dt>
                <dd>
                  ₹{(paymentResult.amount_minor / 100).toFixed(2)} ({paymentResult.amount_minor} paise)
                </dd>
                <dt>Method</dt>
                <dd>{paymentResult.method}</dd>
                <dt>Gateway</dt>
                <dd>{paymentResult.gateway || "—"}</dd>
                <dt>Failure Code</dt>
                <dd>{paymentResult.failure_code || "—"}</dd>
              </dl>

              <h3>Gateway Attempts ({paymentResult.attempts?.length || 0})</h3>
              {paymentResult.attempts?.length ? (
                <table>
                  <thead>
                    <tr>
                      <th>Gateway</th>
                      <th>Status</th>
                      <th>Error</th>
                      <th>Latency</th>
                    </tr>
                  </thead>
                  <tbody>
                    {paymentResult.attempts.map((a) => (
                      <tr key={a.id}>
                        <td>{a.gateway}</td>
                        <td>{a.status}</td>
                        <td>{a.error_code || "—"}</td>
                        <td>{a.latency_ms} ms</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : (
                <p className="hint">No gateway calls were made (e.g., pre-auth risk rejection).</p>
              )}
            </>
          ) : (
            <p className="hint">Submit a payment to inspect status, routed gateway, and attempt latencies.</p>
          )}

          <div style={{ marginTop: "1.25rem" }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <h3 style={{ margin: "0 0 0.5rem" }}>Gateway Health</h3>
              <button type="button" className="btn-secondary" onClick={refreshGatewayHealth}>
                Refresh
              </button>
            </div>
            {gatewayHealth.length > 0 ? (
              <table>
                <thead>
                  <tr>
                    <th>Gateway</th>
                    <th>Rate (5m)</th>
                    <th>Breaker</th>
                  </tr>
                </thead>
                <tbody>
                  {gatewayHealth.map((g) => (
                    <tr key={g.name}>
                      <td>{g.name}</td>
                      <td>{(g.rolling_success_rate * 100).toFixed(1)}%</td>
                      <td>{g.breaker_state}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : (
              <p className="hint">Click Refresh to view live gateway health and circuit breaker states.</p>
            )}
          </div>
        </section>
      </div>
    </main>
  );
}
