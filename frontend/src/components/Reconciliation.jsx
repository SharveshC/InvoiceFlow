import { useState, useEffect, useCallback, useRef } from 'react';
import {
  approveReconciliationMatch,
  getIngestionJobStatus,
  getReconciliationAuditLogs,
  getReconciliationTransactions,
  ingestBankCsv,
  ingestSampleStatement,
  manualMatchTransaction,
  rejectReconciliationMatch,
} from '../services/api';
import CompanyRequiredState from './CompanyRequiredState';
import { CopyButton, SkeletonRows, StatusButton, TabPillContainer } from './MotionPrimitives';
import { useToast } from '../utils/motion';

const STATUS_FILTERS = [
  { key: 'ALL', label: 'All' },
  { key: 'SUGGESTED', label: 'Suggested' },
  { key: 'UNMATCHED', label: 'Unmatched' },
  { key: 'RECONCILED', label: 'Reconciled' },
];

function Reconciliation({ currentCompany, onNavigateToCreateCompany }) {
  const [transactions, setTransactions] = useState([]);
  const [counts, setCounts] = useState({
    all: 0,
    suggested: 0,
    unmatched: 0,
    reconciled: 0,
  });
  const [openInvoices, setOpenInvoices] = useState([]);
  const [auditLogs, setAuditLogs] = useState([]);
  const [statusFilter, setStatusFilter] = useState('ALL');
  const [page, setPage] = useState(1);
  const [pagination, setPagination] = useState({ page: 1, total_pages: 1, total_count: 0 });
  const [selectedTxId, setSelectedTxId] = useState(null);

  const [loading, setLoading] = useState(true);
  const [actionLoading, setActionLoading] = useState(false);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');

  const [activeJob, setActiveJob] = useState(null);
  const [manualInvoiceId, setManualInvoiceId] = useState('');
  const [manualTds, setManualTds] = useState('0.00');

  const fileInputRef = useRef(null);
  const { addToast } = useToast();

  const formatCurrency = (val) => {
    const num = parseFloat(val) || 0;
    return '₹' + num.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  };

  const applyWorkbenchPayload = useCallback((txData, logData) => {
    const txList = txData.transactions || [];
    setTransactions(txList);
    setCounts(txData.counts || { all: 0, suggested: 0, unmatched: 0, reconciled: 0 });
    setOpenInvoices(txData.open_invoices || []);
    setPagination(txData.pagination || { page: 1, total_pages: 1, total_count: 0 });
    setAuditLogs(logData.audit_logs || []);

    setSelectedTxId((prev) => {
      if (prev && txList.some((t) => t.id === prev)) return prev;
      return txList.length > 0 ? txList[0].id : null;
    });
  }, []);

  const fetchWorkbenchData = useCallback(
    async (targetStatus = statusFilter, targetPage = page) => {
      if (!currentCompany) return;
      setLoading(true);
      try {
        const [txData, logData] = await Promise.all([
          getReconciliationTransactions(targetStatus, targetPage),
          getReconciliationAuditLogs(),
        ]);
        applyWorkbenchPayload(txData, logData);
      } catch (err) {
        setError(err.message || 'Failed to load reconciliation data.');
      } finally {
        setLoading(false);
      }
    },
    [currentCompany, statusFilter, page, applyWorkbenchPayload]
  );

  useEffect(() => {
    let ignore = false;
    if (!currentCompany) return;

    Promise.all([
      getReconciliationTransactions(statusFilter, page),
      getReconciliationAuditLogs(),
    ])
      .then(([txData, logData]) => {
        if (!ignore) {
          applyWorkbenchPayload(txData, logData);
        }
      })
      .catch((err) => {
        if (!ignore) {
          setError(err.message || 'Failed to load reconciliation data.');
        }
      })
      .finally(() => {
        if (!ignore) {
          setLoading(false);
        }
      });

    return () => {
      ignore = true;
    };
  }, [currentCompany, statusFilter, page, applyWorkbenchPayload]);

  const activeJobId = activeJob?.id;
  const activeJobStatus = activeJob?.status;

  useEffect(() => {
    if (!activeJobId || (activeJobStatus !== 'PENDING' && activeJobStatus !== 'PROCESSING')) {
      return;
    }

    let cancelled = false;
    const timer = setTimeout(async () => {
      try {
        const job = await getIngestionJobStatus(activeJobId);
        if (cancelled) return;
        setActiveJob(job);
        if (job.status === 'COMPLETED') {
          setSuccess(
            `Statement "${job.file_name}" processed: ${job.processed_rows} new rows ingested, ${job.duplicates_skipped} duplicates skipped.`
          );
          setPage(1);
          await fetchWorkbenchData(statusFilter, 1);
        } else if (job.status === 'FAILED') {
          setError(job.error_log || 'Statement ingestion failed.');
        }
      } catch (err) {
        if (!cancelled) {
          setError(err.message || 'Failed to check ingestion job status.');
        }
      }
    }, 800);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [activeJobId, activeJobStatus, fetchWorkbenchData, statusFilter]);

  const handleFileChange = async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    e.target.value = '';
    setError('');
    setSuccess('');

    try {
      const resp = await ingestBankCsv(file);
      const job = await getIngestionJobStatus(resp.job_id);
      setActiveJob(job);
      if (job.status === 'COMPLETED') {
        setSuccess(
          `Statement "${job.file_name}" processed: ${job.processed_rows} new rows ingested, ${job.duplicates_skipped} duplicates skipped.`
        );
        setPage(1);
        await fetchWorkbenchData(statusFilter, 1);
      } else if (job.status === 'FAILED') {
        setError(job.error_log || 'Statement ingestion failed.');
      }
    } catch (err) {
      setError(err.message || 'Failed to upload bank statement CSV.');
    }
  };

  const handleLoadSample = async () => {
    setError('');
    setSuccess('');
    try {
      const resp = await ingestSampleStatement();
      const job = await getIngestionJobStatus(resp.job_id);
      setActiveJob(job);
      if (job.status === 'COMPLETED') {
        setSuccess(
          `Statement "${job.file_name}" processed: ${job.processed_rows} new rows ingested, ${job.duplicates_skipped} duplicates skipped.`
        );
        setPage(1);
        await fetchWorkbenchData(statusFilter, 1);
      } else if (job.status === 'FAILED') {
        setError(job.error_log || 'Statement ingestion failed.');
      }
    } catch (err) {
      setError(err.message || 'Failed to load sample bank statement.');
    }
  };

  const handleApproveMatch = async (matchId) => {
    setError('');
    setSuccess('');
    setActionLoading(true);

    // Optimistic UI snapshot for rollback on failure
    const prevTransactions = transactions;
    const prevCounts = counts;
    const targetTx = transactions.find((t) =>
      (t.matches || []).some((m) => m.id === matchId)
    );

    if (targetTx) {
      setTransactions((curr) =>
        curr.map((tx) =>
          tx.id !== targetTx.id
            ? tx
            : {
                ...tx,
                status: 'RECONCILED',
                matches: (tx.matches || []).map((m) =>
                  m.id === matchId
                    ? { ...m, status: 'APPROVED' }
                    : m.status === 'SUGGESTED'
                    ? { ...m, status: 'REJECTED' }
                    : m
                ),
              }
        )
      );
      if (targetTx.status === 'SUGGESTED') {
        setCounts((c) => ({
          ...c,
          suggested: Math.max(0, c.suggested - 1),
          reconciled: c.reconciled + 1,
        }));
      }
    }

    try {
      const res = await approveReconciliationMatch(matchId);
      const msg = res.message || 'Match approved and payment recorded.';
      setSuccess(msg);
      addToast(msg, 'success');
      await fetchWorkbenchData(statusFilter, page);
    } catch (err) {
      setTransactions(prevTransactions);
      setCounts(prevCounts);
      const msg = err.message || 'Failed to approve match.';
      setError(msg);
      addToast(msg, 'error');
    } finally {
      setActionLoading(false);
    }
  };

  const handleRejectMatch = async (matchId) => {
    setError('');
    setSuccess('');
    setActionLoading(true);

    // Optimistic UI snapshot for rollback on failure
    const prevTransactions = transactions;
    const prevCounts = counts;
    const targetTx = transactions.find((t) =>
      (t.matches || []).some((m) => m.id === matchId)
    );

    if (targetTx) {
      const updatedMatches = (targetTx.matches || []).map((m) =>
        m.id === matchId ? { ...m, status: 'REJECTED' } : m
      );
      const stillSuggested = updatedMatches.some((m) => m.status === 'SUGGESTED');
      const nextStatus =
        targetTx.status !== 'RECONCILED' && !stillSuggested
          ? 'UNMATCHED'
          : targetTx.status;

      setTransactions((curr) =>
        curr.map((tx) =>
          tx.id !== targetTx.id
            ? tx
            : { ...tx, status: nextStatus, matches: updatedMatches }
        )
      );
      if (targetTx.status === 'SUGGESTED' && nextStatus === 'UNMATCHED') {
        setCounts((c) => ({
          ...c,
          suggested: Math.max(0, c.suggested - 1),
          unmatched: c.unmatched + 1,
        }));
      }
    }

    try {
      const res = await rejectReconciliationMatch(matchId);
      const msg = res.message || 'Match rejected.';
      setSuccess(msg);
      addToast(msg, 'success');
      await fetchWorkbenchData(statusFilter, page);
    } catch (err) {
      setTransactions(prevTransactions);
      setCounts(prevCounts);
      const msg = err.message || 'Failed to reject match.';
      setError(msg);
      addToast(msg, 'error');
    } finally {
      setActionLoading(false);
    }
  };

  const handleManualMatch = async (e) => {
    e.preventDefault();
    if (!selectedTx || !manualInvoiceId) {
      setError('Please select an open invoice to link.');
      return;
    }
    setError('');
    setSuccess('');
    setActionLoading(true);
    try {
      const res = await manualMatchTransaction(
        selectedTx.id,
        Number(manualInvoiceId),
        manualTds || '0.00'
      );
      setSuccess(res.message || 'Transaction linked and payment recorded.');
      setManualInvoiceId('');
      setManualTds('0.00');
      await fetchWorkbenchData(statusFilter, page);
    } catch (err) {
      setError(err.message || 'Failed to link transaction manually.');
    } finally {
      setActionLoading(false);
    }
  };

  if (!currentCompany) {
    return (
      <CompanyRequiredState
        message="You need to create a company profile before you can reconcile bank statements."
        onNavigateToCreateCompany={onNavigateToCreateCompany}
      />
    );
  }

  const selectedTx = transactions.find((t) => t.id === selectedTxId) || null;
  const isJobRunning =
    activeJob && (activeJob.status === 'PENDING' || activeJob.status === 'PROCESSING');

  return (
    <div className="module-container">
      {/* Header Bar */}
      <div className="recon-header">
        <div>
          <h2 className="module-title">Bank Reconciliation</h2>
          <p className="module-subtitle">
            Ingest bank CSV statements, review 3-tier TDS &amp; UTR matches, and settle invoices atomically.
          </p>
        </div>

        <div className="recon-header-actions">
          <input
            ref={fileInputRef}
            type="file"
            accept=".csv"
            onChange={handleFileChange}
            style={{ display: 'none' }}
            aria-label="Upload Bank CSV"
          />
          <button
            type="button"
            className="btn-secondary"
            disabled={isJobRunning}
            onClick={() => fileInputRef.current?.click()}
          >
            {isJobRunning ? 'Processing...' : 'Upload Bank CSV'}
          </button>
          <button
            type="button"
            className="btn-primary"
            disabled={isJobRunning}
            onClick={handleLoadSample}
          >
            Load Sample Statement
          </button>
        </div>
      </div>

      {/* Polling Progress Banner */}
      {isJobRunning && (
        <div className="card recon-poll-banner" role="status" aria-live="polite">
          <span>
            Ingesting <strong>{activeJob.file_name}</strong> — Status: <strong>{activeJob.status}</strong>
            {typeof activeJob.processed_rows === 'number' && activeJob.total_rows > 0
              ? ` (${activeJob.processed_rows}/${activeJob.total_rows} rows)`
              : ''}
          </span>
        </div>
      )}

      {/* Alerts */}
      {success && (
        <div className="dashboard-alert success">
          <span>{success}</span>
          <button type="button" className="alert-close" onClick={() => setSuccess('')}>
            ✕
          </button>
        </div>
      )}
      {error && (
        <div className="dashboard-alert error">
          <span>{error}</span>
          <button type="button" className="alert-close" onClick={() => setError('')}>
            ✕
          </button>
        </div>
      )}

      {/* Filter Tabs */}
      <div className="recon-filter-bar">
        <TabPillContainer
          activeKey={statusFilter}
          className="recon-filter-tabs"
          role="tablist"
          ariaLabel="Reconciliation status filters"
        >
          {STATUS_FILTERS.map((f) => {
            const countVal = counts[f.key.toLowerCase()] ?? 0;
            return (
              <button
                key={f.key}
                type="button"
                role="tab"
                aria-selected={statusFilter === f.key}
                data-active={statusFilter === f.key}
                className={`recon-filter-btn ${statusFilter === f.key ? 'active' : ''}`}
                onClick={() => {
                  setStatusFilter(f.key);
                  setPage(1);
                }}
              >
                <span>{f.label}</span>
                <span className="recon-filter-count">{countVal}</span>
              </button>
            );
          })}
        </TabPillContainer>

        {pagination.total_pages > 1 && (
          <div className="recon-pagination">
            <button
              type="button"
              className="btn-secondary btn-small"
              disabled={page <= 1}
              onClick={() => setPage((p) => Math.max(1, p - 1))}
            >
              Prev
            </button>
            <span className="recon-page-label">
              Page {pagination.page} of {pagination.total_pages}
            </span>
            <button
              type="button"
              className="btn-secondary btn-small"
              disabled={page >= pagination.total_pages}
              onClick={() => setPage((p) => Math.min(pagination.total_pages, p + 1))}
            >
              Next
            </button>
          </div>
        )}
      </div>

      {/* Split-Screen Workbench */}
      {loading ? (
        <div className="card" style={{ padding: '20px' }}>
          <SkeletonRows rows={6} height={52} />
        </div>
      ) : transactions.length === 0 ? (
        <div className="card empty-state-box">
          <h4>No bank transactions found</h4>
          <p>
            Upload a bank statement CSV (HDFC, ICICI, or standard template) or click &ldquo;Load Sample Statement&rdquo; to test the reconciliation engine.
          </p>
        </div>
      ) : (
        <div className="recon-workbench">
          {/* Left Pane: Transaction List */}
          <div className="card recon-list-pane">
            <div className="recon-pane-header">
              <span>Bank Transactions ({pagination.total_count})</span>
            </div>
            <div className="recon-list">
              {transactions.map((tx) => {
                const isSelected = tx.id === selectedTxId;
                return (
                  <button
                    key={tx.id}
                    type="button"
                    className={`recon-row ${isSelected ? 'selected' : ''}`}
                    onClick={() => {
                      setSelectedTxId(tx.id);
                      setManualInvoiceId('');
                      setManualTds('0.00');
                    }}
                  >
                    <div className="recon-row-top">
                      <span className="recon-row-date">{tx.transaction_date}</span>
                      <span
                        className={`recon-amount ${
                          tx.transaction_type === 'CREDIT' ? 'credit' : 'debit'
                        }`}
                      >
                        {tx.transaction_type === 'CREDIT' ? '+' : '-'}
                        {formatCurrency(tx.amount)}
                      </span>
                    </div>
                    <div className="recon-row-narration">{tx.narration}</div>
                    <div className="recon-row-meta">
                      <span className={`recon-status-pill status-${tx.status.toLowerCase()}`}>
                        {tx.status}
                      </span>
                      {tx.utr_number && <span className="recon-utr-tag">UTR: {tx.utr_number}</span>}
                    </div>
                  </button>
                );
              })}
            </div>
          </div>

          {/* Right Pane: Selected Transaction Detail & Actions */}
          <div className="card recon-detail-pane">
            {!selectedTx ? (
              <div className="empty-state-box">
                <p>Select a transaction on the left to inspect match details.</p>
              </div>
            ) : (
              <div className="recon-detail-content">
                <div className="recon-detail-header">
                  <div>
                    <span className={`recon-status-pill status-${selectedTx.status.toLowerCase()}`}>
                      {selectedTx.status}
                    </span>
                    <h3 className="recon-detail-amount">
                      {selectedTx.transaction_type === 'CREDIT' ? '+' : '-'}
                      {formatCurrency(selectedTx.amount)}
                    </h3>
                  </div>
                  <div className="recon-detail-date">
                    <span>{selectedTx.transaction_date}</span>
                    <span>{selectedTx.transaction_type}</span>
                  </div>
                </div>

                <div className="recon-meta-grid">
                  <div className="recon-meta-item">
                    <span className="detail-label">Narration</span>
                    <span className="recon-meta-value">{selectedTx.narration}</span>
                  </div>
                  <div className="recon-meta-item">
                    <span className="detail-label">UTR / Reference</span>
                    <span className="recon-meta-value" style={{ display: 'inline-flex', alignItems: 'center', gap: '6px' }}>
                      <span>{selectedTx.utr_number || 'None'}</span>
                      {selectedTx.utr_number && (
                        <CopyButton value={selectedTx.utr_number} label="Copy UTR" />
                      )}
                    </span>
                  </div>
                  <div className="recon-meta-item">
                    <span className="detail-label">Fingerprint (SHA-256)</span>
                    <span className="recon-meta-mono" style={{ display: 'inline-flex', alignItems: 'center', gap: '6px' }}>
                      <span>{selectedTx.row_hash.slice(0, 20)}...</span>
                      <CopyButton value={selectedTx.row_hash} label="Copy SHA-256 hash" />
                    </span>
                  </div>
                </div>

                {/* Matches Section */}
                <div className="recon-section">
                  <h4 className="recon-section-title">Match Candidates</h4>
                  {(!selectedTx.matches || selectedTx.matches.length === 0) ? (
                    <p className="recon-muted-note">
                      {selectedTx.transaction_type === 'DEBIT'
                        ? 'Debit transactions are ignored for customer invoice reconciliation.'
                        : 'No automatic matches suggested for this credit.'}
                    </p>
                  ) : (
                    <div className="recon-match-list">
                      {selectedTx.matches.map((m) => {
                        const confPct = Math.round(parseFloat(m.confidence_score) * 100);
                        const tdsVal = parseFloat(m.tds_deducted) || 0;
                        const settledTotal = parseFloat(selectedTx.amount) + tdsVal;
                        return (
                          <div key={m.id} className="recon-match-card">
                            <div className="recon-match-top">
                              <div>
                                <span className="recon-match-type">{m.match_type_display}</span>
                                <div className="recon-match-invoice">
                                  {m.invoice_number} — {m.customer_name}
                                </div>
                              </div>
                              <span className="recon-confidence-badge">{confPct}% Match</span>
                            </div>

                            <div className="recon-match-breakdown">
                              <div>
                                <span className="detail-label">Cash Received</span>
                                <span>{formatCurrency(selectedTx.amount)}</span>
                              </div>
                              <div>
                                <span className="detail-label">TDS Deducted</span>
                                <span>{formatCurrency(tdsVal)}</span>
                              </div>
                              <div>
                                <span className="detail-label">Invoice Settlement</span>
                                <span>{formatCurrency(settledTotal)}</span>
                              </div>
                            </div>

                            {m.split_invoice_ids && m.split_invoice_ids.length > 1 && (
                              <div className="recon-muted-note">
                                Split payment covering {m.split_invoice_ids.length} open invoices.
                              </div>
                            )}

                            {m.status === 'SUGGESTED' && selectedTx.status !== 'RECONCILED' ? (
                              <div className="recon-match-actions">
                                <StatusButton
                                  type="button"
                                  className="btn-primary btn-small"
                                  disabled={actionLoading}
                                  status={actionLoading ? 'loading' : 'idle'}
                                  loadingText="Settling..."
                                  onClick={() => handleApproveMatch(m.id)}
                                >
                                  Approve &amp; Settle
                                </StatusButton>
                                <button
                                  type="button"
                                  className="btn-secondary btn-small"
                                  disabled={actionLoading}
                                  onClick={() => handleRejectMatch(m.id)}
                                >
                                  Reject
                                </button>
                              </div>
                            ) : (
                              <div className="recon-match-status-row">
                                <span className={`recon-status-pill status-${m.status.toLowerCase()}`}>
                                  {m.status}
                                </span>
                                {m.approved_by_name && (
                                  <span className="recon-muted-note">
                                    Approved by {m.approved_by_name}
                                  </span>
                                )}
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>

                {/* Manual Match Form */}
                {selectedTx.transaction_type === 'CREDIT' &&
                  selectedTx.status !== 'RECONCILED' && (
                    <div className="recon-section">
                      <h4 className="recon-section-title">Manual Invoice Link</h4>
                      {openInvoices.length === 0 ? (
                        <p className="recon-muted-note">No open unpaid invoices available.</p>
                      ) : (
                        <form onSubmit={handleManualMatch} className="recon-manual-form">
                          <div className="form-group">
                            <label htmlFor="manual-invoice-select">Select Open Invoice</label>
                            <select
                              id="manual-invoice-select"
                              value={manualInvoiceId}
                              onChange={(e) => setManualInvoiceId(e.target.value)}
                              disabled={actionLoading}
                            >
                              <option value="">-- Choose an invoice --</option>
                              {openInvoices.map((inv) => (
                                <option key={inv.id} value={inv.id}>
                                  {inv.invoice_number} — {inv.customer_name} (Due:{' '}
                                  {formatCurrency(inv.remaining_amount)})
                                </option>
                              ))}
                            </select>
                          </div>

                          <div className="form-group">
                            <label htmlFor="manual-tds-input">TDS Deducted (₹)</label>
                            <input
                              id="manual-tds-input"
                              type="number"
                              step="0.01"
                              min="0"
                              value={manualTds}
                              onChange={(e) => setManualTds(e.target.value)}
                              disabled={actionLoading}
                            />
                          </div>

                          <button
                            type="submit"
                            className="btn-primary btn-small"
                            disabled={actionLoading || !manualInvoiceId}
                          >
                            Link &amp; Approve
                          </button>
                        </form>
                      )}
                    </div>
                  )}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Immutable Audit Trail */}
      {auditLogs.length > 0 && (
        <section className="card recon-audit-section">
          <h4 className="recon-section-title">Immutable Reconciliation Audit Log</h4>
          <div className="recon-audit-list">
            {auditLogs.slice(0, 10).map((log) => (
              <div key={log.id} className="recon-audit-item">
                <span className="recon-audit-action">{log.action}</span>
                <span className="recon-audit-meta">
                  {log.target_type}#{log.target_id} by {log.actor_username}
                </span>
                <span className="recon-audit-time">
                  {new Date(log.created_at).toLocaleString()}
                </span>
              </div>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}

export default Reconciliation;
