import React, { useState, useEffect, useCallback, useMemo } from 'react';
import { useParams, useNavigate, Link } from 'react-router-dom';
import PageHeader from '@/layouts/PageHeader';
import Badge from '@/components/ui/Badge';
import Button from '@/components/ui/Button';
import Skeleton from '@/components/ui/Skeleton';
import Alert from '@/components/feedback/Alert';
import Tabs from '@/components/ui/Tabs';
import ConfirmDialog from '@/components/ui/ConfirmDialog';
import { RunObservabilityPanel } from '@/components/runs/RunObservabilityPanel';
import { InspectionReportViewer } from '@/components/runs/InspectionReportViewer';
import { runsApi } from '@/services/runsApi';
import { mcpApi } from '@/services/mcpApi';
import { sandboxApi } from '@/services/sandboxApi';
import {
  ChevronLeft,
  Clock,
  Terminal,
  Ban,
  RefreshCw,
  CheckCircle2,
  XCircle,
  AlertCircle,
  Cpu,
  FileSearch,
  Activity,
  Layers,
  Database,
  Radio,
  FolderGit2,
  ShieldAlert,
  HelpCircle,
  Plug,
} from 'lucide-react';

const STATUS_VARIANT = {
  queued: 'default',
  running: 'cyan',
  waiting_approval: 'yellow',
  completed: 'green',
  failed: 'red',
  cancelled: 'default',
};

const STATUS_ICON = {
  queued: Clock,
  running: Cpu,
  waiting_approval: Clock,
  completed: CheckCircle2,
  failed: AlertCircle,
  cancelled: Ban,
};

function formatDuration(seconds) {
  if (seconds == null) return '—';
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const m = Math.floor(seconds / 60);
  const s = Math.round(seconds % 60);
  return `${m}m ${s}s`;
}

function formatTs(ts) {
  if (!ts) return '—';
  return new Date(ts).toLocaleString();
}

function MetaCell({ label, value, icon: Icon }) {
  return (
    <div className="p-3 bg-surface-elevated border border-border rounded flex flex-col gap-1">
      <div className="flex items-center gap-1.5 text-text-secondary">
        {Icon && <Icon size={11} />}
        <span className="text-[10px] font-mono uppercase tracking-wider">{label}</span>
      </div>
      <span className="text-xs font-mono text-text-primary break-all">{value}</span>
    </div>
  );
}

/**
 * RunDetailPage
 *
 * Dedicated page at /runs/:runId providing full agent run detail:
 *   - Run header (ID, status, command, duration)
 *   - Metadata grid (timestamps, target path, repository, source)
 *   - 4-Tab engineering view:
 *       1. EXECUTION: 12-stage stepper, real-time log stream, and event audit trail
 *       2. REPORT: InspectionReportViewer with verified GitHub commit links and export
 *       3. TELEMETRY: Detailed token usage, models used, and stage durations
 *       4. DIAGNOSTICS: Error codes, failed stages, correlation IDs, and recovery advice
 *   - Cancel action with confirmation modal for cancellable runs
 */
export function RunDetailPage() {
  const { runId } = useParams();
  const navigate = useNavigate();

  const [run, setRun] = useState(null);
  const [telemetry, setTelemetry] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [refreshing, setRefreshing] = useState(false);

  // Tab State: 'execution' | 'report' | 'telemetry' | 'diagnostics' | 'sandbox' | 'delivery'
  const [activeTab, setActiveTab] = useState('execution');
  const [reviewCommentText, setReviewCommentText] = useState('');
  const [reviewDeliveryMode, setReviewDeliveryMode] = useState('review_only');
  const [deliveryBranchInput, setDeliveryBranchInput] = useState('');
  const [deliveryCommitMsgInput, setDeliveryCommitMsgInput] = useState('');
  const [expandedReviewFiles, setExpandedReviewFiles] = useState({});
  const [deliveryActionLoading, setDeliveryActionLoading] = useState(false);

  const [cancelDialogOpen, setCancelDialogOpen] = useState(false);
  const [cancelLoading, setCancelLoading] = useState(false);
  const [cancelError, setCancelError] = useState(null);
  const [mcpExecutions, setMcpExecutions] = useState([]);
  const [mcpApprovals, setMcpApprovals] = useState([]);
  const [sandboxExecutions, setSandboxExecutions] = useState([]);
  const [expandedSandboxFailures, setExpandedSandboxFailures] = useState({});
  const [approvalBusy, setApprovalBusy] = useState(false);
  const [approvalNotice, setApprovalNotice] = useState(null);

  const fetchRun = useCallback(
    async (isRefresh = false) => {
      if (isRefresh) {
        setRefreshing(true);
      } else {
        setLoading(true);
        setError(null);
      }

      try {
        const [runData, telData, mcpExecRes, mcpApprRes, sandboxRes] = await Promise.allSettled([
          runsApi.getRun(runId),
          runsApi.getRunTelemetry(runId),
          mcpApi?.getExecutions ? mcpApi.getExecutions({ agent_run_id: runId }) : Promise.resolve({ executions: [] }),
          mcpApi?.getApprovals ? mcpApi.getApprovals({ agent_run_id: runId }) : Promise.resolve({ approvals: [] }),
          sandboxApi?.getRunSandboxExecutions ? sandboxApi.getRunSandboxExecutions(runId) : Promise.resolve({ executions: [] }),
        ]);

        if (mcpExecRes.status === 'fulfilled' && mcpExecRes.value?.executions) {
          setMcpExecutions(mcpExecRes.value.executions);
        }
        if (mcpApprRes.status === 'fulfilled' && mcpApprRes.value?.approvals) {
          setMcpApprovals(mcpApprRes.value.approvals);
        }
        if (sandboxRes.status === 'fulfilled' && sandboxRes.value?.executions) {
          setSandboxExecutions(sandboxRes.value.executions);
        }

        if (runData.status === 'fulfilled' && runData.value) {
          setRun(runData.value);
          // Set initial default tab: if completed inspect run, prefer report
          if (!isRefresh && runData.value.command === 'inspect' && runData.value.status === 'completed' && runData.value.result) {
            setActiveTab('report');
          } else if (!isRefresh && runData.value.command === 'test' && runData.value.status === 'completed') {
            setActiveTab('sandbox');
          } else if (!isRefresh && runData.value.status === 'failed') {
            setActiveTab('diagnostics');
          }
        } else {
          setError('Run not found.');
          setRun(null);
        }

        if (telData.status === 'fulfilled' && telData.value) {
          setTelemetry(telData.value);
        }
      } catch (err) {
        setError(err?.message || 'Failed to load run details.');
        setRun(null);
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [runId],
  );

  useEffect(() => {
    fetchRun(false);
  }, [fetchRun]);

  const handleCancel = useCallback(async () => {
    if (!run) return;
    setCancelLoading(true);
    setCancelError(null);
    try {
      await runsApi.cancelRun(run.id);
      setCancelDialogOpen(false);
      await fetchRun(true);
    } catch (err) {
      setCancelError(err?.message || 'Cancellation request failed.');
    } finally {
      setCancelLoading(false);
    }
  }, [run, fetchRun]);

  const handleRunUpdate = useCallback(
    (evt) => {
      if (!evt) return;
      const { event_type, to_status } = evt;
      if (
        event_type === 'run.completed' ||
        to_status === 'completed' ||
        event_type === 'run.failed' ||
        to_status === 'failed' ||
        event_type === 'run.cancelled' ||
        to_status === 'cancelled' ||
        event_type === 'sandbox.completed' ||
        event_type === 'sandbox.failed' ||
        event_type === 'sandbox.timed_out' ||
        event_type === 'sandbox.cancelled' ||
        event_type === 'coding.verification.finalized' ||
        event_type === 'coding.repair_approval.required' ||
        event_type === 'coding.review.awaiting_developer' ||
        event_type === 'coding.delivery_approval.required' ||
        event_type === 'coding.delivery.finalized'
      ) {
        // Re-fetch full run data upon terminal transition to load result or error
        fetchRun(true);
      }
    },
    [fetchRun],
  );

  const isTerminal = useMemo(() => {
    return ['completed', 'failed', 'cancelled'].includes(run?.status);
  }, [run?.status]);

  // Tab definitions
  const tabs = useMemo(() => {
    const list = [
      { id: 'execution', label: 'Execution Timeline', icon: <Activity size={14} /> },
    ];

    if (run?.command === 'inspect') {
      list.push({
        id: 'report',
        label: 'Inspection Report',
        icon: <FileSearch size={14} />,
        count: run.result?.findings ? run.result.findings.length : undefined,
      });
    }

    list.push({
      id: 'telemetry',
      label: 'Telemetry & Usage',
      icon: <Database size={14} />,
    });

    if (mcpExecutions.length > 0 || mcpApprovals.length > 0) {
      list.push({
        id: 'mcp',
        label: 'MCP Tools',
        icon: <Plug size={14} />,
        count: mcpExecutions.length + mcpApprovals.length,
      });
    }

    if (run?.command === 'test' || run?.command === 'coding' || sandboxExecutions.length > 0) {
      list.push({
        id: 'sandbox',
        label: 'Code Sandbox',
        icon: <Terminal size={14} />,
        count: sandboxExecutions.length > 0 ? sandboxExecutions.length : undefined,
      });
    }

    if (run?.command === 'coding') {
      list.push({
        id: 'delivery',
        label: 'Review & Delivery',
        icon: <FolderGit2 size={14} />,
      });
    }

    if (run?.status === 'failed' || run?.error) {
      list.push({
        id: 'diagnostics',
        label: 'Failure Diagnostics',
        icon: <ShieldAlert size={14} />,
      });
    }

    return list;
  }, [run, mcpExecutions.length, mcpApprovals.length, sandboxExecutions.length]);

  const pendingMcpForRun = useMemo(
    () => mcpApprovals.find((a) => a.status === 'pending'),
    [mcpApprovals]
  );

  const handleRunApprovalDecision = useCallback(
    async (approved) => {
      if (!run) return;
      setApprovalBusy(true);
      setApprovalNotice(null);
      try {
        if (pendingMcpForRun && mcpApi?.decideApproval) {
          await mcpApi.decideApproval(pendingMcpForRun.id, {
            approved,
            reason: approved ? 'Approved in Run Detail Console' : 'Rejected in Run Detail Console',
          });
        } else if (runsApi?.approveRun) {
          await runsApi.approveRun(run.id, {
            approved,
            reason: approved ? 'Approved in Run Detail Console' : 'Rejected in Run Detail Console',
          });
        }
        setApprovalNotice(`Run ${approved ? 'approved and resumed' : 'rejected and cancelled'}.`);
        await fetchRun(true);
      } catch (err) {
        setApprovalNotice(err?.message || 'Failed to submit approval decision.');
      } finally {
        setApprovalBusy(false);
      }
    },
    [run, pendingMcpForRun, fetchRun]
  );

  // ── Loading skeleton ──
  if (loading) {
    return (
      <div className="flex flex-col gap-6 p-6" data-testid="run-detail-loading">
        <Skeleton className="h-8 w-48" />
        <Skeleton className="h-24 w-full" />
        <Skeleton className="h-64 w-full" />
        <Skeleton className="h-48 w-full" />
      </div>
    );
  }

  // ── Error / Not Found ──
  if (error || !run) {
    return (
      <div className="flex flex-col gap-6 p-6" data-testid="run-detail-error">
        <Link
          to="/runs"
          className="flex items-center gap-1.5 text-xs font-mono text-text-secondary hover:text-text-primary transition-colors w-fit"
        >
          <ChevronLeft size={14} />
          BACK TO RUNS
        </Link>
        <Alert variant="danger" title="FAILED TO LOAD RUN">
          {error || `Run '${runId}' could not be found.`}
        </Alert>
        <Button variant="outline" size="sm" onClick={() => fetchRun(false)} className="w-fit">
          <RefreshCw size={14} className="mr-1.5" />
          RETRY
        </Button>
      </div>
    );
  }

  const StatusIcon = STATUS_ICON[run.status] || Clock;

  return (
    <div className="flex flex-col gap-6 p-4 sm:p-6" data-testid="run-detail-page">
      {/* ── Breadcrumb ── */}
      <Link
        to="/runs"
        className="flex items-center gap-1.5 text-xs font-mono text-text-secondary hover:text-text-primary transition-colors w-fit"
        data-testid="back-to-runs"
      >
        <ChevronLeft size={14} />
        RUNS DASHBOARD
      </Link>

      {/* ── Page Header ── */}
      <PageHeader
        title={
          <div className="flex items-center gap-3 flex-wrap">
            <StatusIcon
              size={20}
              className={
                run.status === 'completed'
                  ? 'text-status-success'
                  : run.status === 'failed'
                  ? 'text-status-danger'
                  : run.status === 'running'
                  ? 'text-accent-primary animate-pulse'
                  : 'text-text-secondary'
              }
            />
            <span className="font-mono font-bold text-text-primary truncate max-w-xs" title={run.id}>
              RUN {run.id.slice(0, 8).toUpperCase()}
            </span>
            <Badge variant={STATUS_VARIANT[run.status] || 'default'} size="sm">
              {(run.status || 'unknown').replace(/_/g, ' ').toUpperCase()}
            </Badge>
            <Badge variant="cyan" size="sm">
              <Terminal size={10} className="mr-1" />
              {(run.command || 'unknown').toUpperCase()}
            </Badge>
            {/* Live stream status indicator */}
            {!isTerminal ? (
              <span className="inline-flex items-center gap-1 text-[11px] font-mono text-accent-highlight bg-accent-primary/10 border border-accent-primary/30 px-2 py-0.5 rounded">
                <Radio size={10} className="animate-pulse text-accent-primary" />
                LIVE SSE
              </span>
            ) : (
              <span className="text-[11px] font-mono text-text-secondary px-2 py-0.5 bg-surface-elevated rounded border border-border">
                TERMINAL
              </span>
            )}
          </div>
        }
        actions={
          <div className="flex items-center gap-2 flex-wrap">
            <Button
              variant="ghost"
              size="sm"
              onClick={() => fetchRun(true)}
              disabled={refreshing}
              aria-label="Refresh run"
              leftIcon={<RefreshCw size={14} className={refreshing ? 'animate-spin' : ''} />}
            >
              {refreshing ? 'Refreshing...' : 'Refresh'}
            </Button>
            {run.is_cancellable && (
              <Button
                variant="danger"
                size="sm"
                onClick={() => setCancelDialogOpen(true)}
                data-testid="cancel-run-btn"
                leftIcon={<Ban size={14} />}
              >
                Cancel Run
              </Button>
            )}
          </div>
        }
      />

      {/* ── Metadata Grid ── */}
      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-3">
        <MetaCell label="Run ID" value={run.id} icon={Terminal} />
        <MetaCell label="Duration" value={formatDuration(run.duration_seconds)} icon={Clock} />
        <MetaCell label="Target Scope" value={run.target_path || '<workspace root>'} icon={Layers} />
        <MetaCell
          label="Repository"
          value={run.repository ? run.repository.full_name : 'Local / Workspace'}
          icon={FolderGit2}
        />
        <MetaCell label="Created At" value={formatTs(run.created_at)} />
        <MetaCell label="Started At" value={formatTs(run.started_at)} />
        <MetaCell label="Completed At" value={formatTs(run.completed_at)} />
        <MetaCell label="Execution Source" value={(run.source || '—').toUpperCase()} />
        {run.commit_sha && (
          <MetaCell label="Commit SHA" value={run.commit_sha.slice(0, 8)} />
        )}
      </div>

      {/* ── Task Description ── */}
      {run.task_description && (
        <div className="p-3.5 bg-surface-elevated border border-border rounded flex flex-col gap-1">
          <span className="text-[10px] font-mono uppercase tracking-wider text-text-secondary font-bold">
            Task Instruction / Objective
          </span>
          <p className="text-xs font-sans text-text-primary leading-relaxed">
            {run.task_description}
          </p>
        </div>
      )}

      {/* ── Human Approval Gate Banner ── */}
      {(run.status === 'waiting_approval' || approvalNotice) && (
        <div
          className="p-4 bg-status-warning/10 border border-status-warning/40 rounded flex flex-col sm:flex-row sm:items-center justify-between gap-3"
          data-testid="run-approval-banner"
        >
          <div className="flex flex-col gap-1">
            <span className="text-xs font-mono font-bold text-text-primary uppercase">
              {pendingMcpForRun
                ? `MCP TOOL APPROVAL REQUIRED: ${pendingMcpForRun.tool_name}`
                : 'HUMAN AUTHORIZATION REQUIRED'}
            </span>
            <span className="text-xs font-mono text-text-secondary">
              {approvalNotice ||
                pendingMcpForRun?.reason ||
                'This run paused at a policy gate awaiting explicit operator confirmation.'}
            </span>
          </div>
          {run.status === 'waiting_approval' && (
            <div className="flex items-center gap-2 shrink-0">
              <Button
                variant="primary"
                size="sm"
                leftIcon={<CheckCircle2 size={14} />}
                disabled={approvalBusy}
                onClick={() => handleRunApprovalDecision(true)}
                data-testid="approve-resume-btn"
              >
                Approve &amp; Resume
              </Button>
              <Button
                variant="danger"
                size="sm"
                leftIcon={<XCircle size={14} />}
                disabled={approvalBusy}
                onClick={() => handleRunApprovalDecision(false)}
                data-testid="reject-run-btn"
              >
                Reject Run
              </Button>
            </div>
          )}
        </div>
      )}

      {/* ── Tabbed View ── */}
      <div className="flex flex-col gap-4">
        <Tabs tabs={tabs} activeTab={activeTab} onChange={setActiveTab} />

        {/* Tab 1: Execution & Observability Timeline */}
        {activeTab === 'execution' && (
          <div className="flex flex-col gap-4" data-testid="tab-content-execution">
            <RunObservabilityPanel run={run} onRunUpdate={handleRunUpdate} />
          </div>
        )}

        {/* Tab 2: Inspection Report Viewer */}
        {activeTab === 'report' && (
          <div className="flex flex-col gap-4" data-testid="tab-content-report">
            {run.result ? (
              <InspectionReportViewer
                report={run.result}
                repository={run.repository}
                commitSha={run.commit_sha}
                runId={run.id}
              />
            ) : (
              <div className="p-8 border border-dashed border-border rounded text-center bg-bg-secondary">
                <FileSearch size={24} className="mx-auto text-text-secondary mb-2" />
                <h4 className="font-mono text-sm font-bold text-text-primary uppercase mb-1">
                  REPORT NOT READY
                </h4>
                <p className="text-xs font-mono text-text-secondary">
                  {isTerminal
                    ? 'No inspection deliverables were generated by this run.'
                    : 'The inspection workflow is currently executing. Results will populate upon completion.'}
                </p>
              </div>
            )}
          </div>
        )}

        {/* Tab 3: Detailed Telemetry & Usage */}
        {activeTab === 'telemetry' && (
          <div className="flex flex-col gap-5" data-testid="tab-content-telemetry">
            {/* Tokens & Models Card */}
            <div className="p-5 bg-surface-elevated border border-border rounded flex flex-col gap-4">
              <span className="text-xs font-mono font-bold uppercase tracking-wider text-text-secondary">
                LLM Token Usage & Model Metadata
              </span>
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                <div className="p-3 bg-bg-secondary border border-border rounded flex flex-col gap-1">
                  <span className="text-[11px] font-mono text-text-secondary">TOTAL TOKENS</span>
                  <span className="text-xl font-mono font-bold text-accent-highlight">
                    {(telemetry?.total_tokens ?? 0).toLocaleString()}
                  </span>
                </div>
                <div className="p-3 bg-bg-secondary border border-border rounded flex flex-col gap-1">
                  <span className="text-[11px] font-mono text-text-secondary">PROMPT TOKENS</span>
                  <span className="text-xl font-mono font-bold text-text-primary">
                    {(telemetry?.prompt_tokens ?? 0).toLocaleString()}
                  </span>
                </div>
                <div className="p-3 bg-bg-secondary border border-border rounded flex flex-col gap-1">
                  <span className="text-[11px] font-mono text-text-secondary">COMPLETION TOKENS</span>
                  <span className="text-xl font-mono font-bold text-accent-secondary">
                    {(telemetry?.completion_tokens ?? 0).toLocaleString()}
                  </span>
                </div>
              </div>

              {telemetry?.models_used?.length > 0 && (
                <div className="flex items-center gap-2 text-xs font-mono pt-1">
                  <span className="text-text-secondary">Models Employed:</span>
                  <div className="flex flex-wrap gap-1.5">
                    {telemetry.models_used.map((m, i) => (
                      <Badge key={i} variant="cyan" size="sm">{m}</Badge>
                    ))}
                  </div>
                </div>
              )}
            </div>

            {/* Stage Timing Breakdown */}
            {telemetry?.stages && telemetry.stages.length > 0 && (
              <div className="p-5 bg-surface-elevated border border-border rounded flex flex-col gap-3">
                <span className="text-xs font-mono font-bold uppercase tracking-wider text-text-secondary">
                  Workflow Stage Execution Durations
                </span>
                <div className="divide-y divide-border border border-border rounded overflow-hidden">
                  {telemetry.stages.map((st, i) => (
                    <div key={i} className="p-2.5 bg-bg-secondary flex items-center justify-between text-xs font-mono">
                      <div className="flex items-center gap-2">
                        <span className="text-accent-primary font-bold">{st.stage || `Stage ${i + 1}`}</span>
                        {st.node && <span className="text-text-secondary">({st.node})</span>}
                      </div>
                      <span className="text-text-primary font-semibold">
                        {st.duration_ms ? `${(st.duration_ms / 1000).toFixed(2)}s` : '—'}
                      </span>
                    </div>
                  ))}
                </div>
              </div>
            )}

            {/* Transparent Cost Notice */}
            <div className="p-4 bg-bg-secondary border border-border rounded flex items-start gap-3 text-xs font-mono text-text-secondary">
              <HelpCircle size={15} className="text-accent-secondary shrink-0 mt-0.5" />
              <div className="flex flex-col gap-1">
                <span className="font-bold text-text-primary uppercase">Monetary Cost Policy</span>
                <p className="leading-relaxed">
                  Monetary cost calculation is disabled because upstream AI provider interfaces do not supply verified billing rates in real-time execution payloads. Token metrics above reflect authoritative backend usage counts.
                </p>
              </div>
            </div>
          </div>
        )}

            {/* Tab 4: MCP Tools Activity */}
        {activeTab === 'mcp' && (
          <div className="flex flex-col gap-4" data-testid="tab-content-mcp">
            <div className="p-4 bg-surface-elevated border border-border rounded flex flex-col gap-3">
              <span className="text-xs font-mono font-bold uppercase tracking-wider text-text-secondary">
                MCP Execution &amp; Approval Activity ({mcpExecutions.length} executions)
              </span>
              {mcpExecutions.length === 0 ? (
                <p className="text-xs font-mono text-text-secondary">No MCP tool executions recorded yet.</p>
              ) : (
                <div className="divide-y divide-border border border-border rounded overflow-hidden">
                  {mcpExecutions.map((ex) => (
                    <div key={ex.id} className="p-2.5 bg-bg-secondary flex items-center justify-between gap-2 text-xs font-mono">
                      <span className="text-accent-secondary font-semibold">{ex.tool_name}</span>
                      <div className="flex items-center gap-3">
                        <Badge variant={ex.status === 'succeeded' ? 'success' : 'warning'} size="sm">
                          {String(ex.status).toUpperCase()}
                        </Badge>
                        <span className="text-text-secondary">
                          {ex.duration_ms != null ? `${Number(ex.duration_ms).toFixed(1)}ms` : '—'}
                        </span>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        )}

        {/* Tab 5: Code Sandbox Executions */}
        {activeTab === 'sandbox' && (
          <div className="flex flex-col gap-4" data-testid="tab-content-sandbox">
            {run?.command === 'coding' &&
              run?.result &&
              typeof run.result === 'object' &&
              ('verification_status' in run.result ||
                'latest_verification' in run.result ||
                Array.isArray(run.result.repair_attempts)) && (
                <div
                  className="p-4 bg-surface-elevated border border-border rounded flex flex-col gap-3"
                  data-testid="coding-verification-panel"
                >
                  <div className="flex items-center justify-between gap-2 flex-wrap">
                    <span className="text-xs font-mono font-bold uppercase tracking-wider text-text-secondary">
                      Coding Agent Verification &amp; Repair Loop
                    </span>
                    <div className="flex items-center gap-2 flex-wrap">
                      {run.result.verification_status && (
                        <Badge
                          variant={
                            run.result.verification_status === 'passed'
                              ? 'green'
                              : run.result.verification_status === 'verification_unavailable' ||
                                run.result.verification_status === 'timed_out' ||
                                run.result.verification_status === 'pending'
                              ? 'yellow'
                              : 'red'
                          }
                          size="sm"
                        >
                          VERIFICATION: {String(run.result.verification_status).toUpperCase()}
                        </Badge>
                      )}
                      <Badge
                        variant={run.result.functional_verification_pending === false ? 'green' : 'yellow'}
                        size="sm"
                      >
                        {run.result.functional_verification_pending === false
                          ? 'FUNCTIONALLY VERIFIED'
                          : 'VERIFICATION PENDING'}
                      </Badge>
                    </div>
                  </div>

                  {run.result.latest_verification && (
                    <div className="p-2.5 bg-bg-secondary border border-border rounded flex flex-col gap-2 text-xs font-mono">
                      <div className="flex items-center justify-between gap-2 flex-wrap">
                        <span className="text-text-primary font-bold">
                          Latest Verification (Attempt #{run.result.latest_verification.attempt_number ?? 0})
                        </span>
                        <span className="text-[11px] text-text-secondary">
                          profiles:{' '}
                          {(run.result.latest_verification.command_profiles_executed || []).join(', ') || 'none'}
                        </span>
                      </div>
                      {run.result.latest_verification.total_tests != null && (
                        <div className="grid grid-cols-2 sm:grid-cols-5 gap-2 text-[11px]">
                          <div>
                            <span className="text-[10px] text-text-secondary uppercase block">Total</span>
                            <span className="font-bold">{run.result.latest_verification.total_tests}</span>
                          </div>
                          <div>
                            <span className="text-[10px] text-text-secondary uppercase block">Passed</span>
                            <span className="font-bold text-status-success">
                              {run.result.latest_verification.passed_tests ?? 0}
                            </span>
                          </div>
                          <div>
                            <span className="text-[10px] text-text-secondary uppercase block">Failed</span>
                            <span className="font-bold text-status-danger">
                              {run.result.latest_verification.failed_tests ?? 0}
                            </span>
                          </div>
                          <div>
                            <span className="text-[10px] text-text-secondary uppercase block">Skipped</span>
                            <span className="font-bold text-status-warning">
                              {run.result.latest_verification.skipped_tests ?? 0}
                            </span>
                          </div>
                          <div>
                            <span className="text-[10px] text-text-secondary uppercase block">Errors</span>
                            <span className="font-bold text-status-danger">
                              {run.result.latest_verification.error_count ?? 0}
                            </span>
                          </div>
                        </div>
                      )}
                      {run.result.latest_verification.summary && (
                        <p className="text-[11px] text-text-secondary">{run.result.latest_verification.summary}</p>
                      )}
                    </div>
                  )}

                  {Array.isArray(run.result.failure_analyses) && run.result.failure_analyses.length > 0 && (
                    <div className="flex flex-col gap-1.5">
                      <span className="text-[10px] font-mono font-bold uppercase text-text-secondary">
                        Failure Analyses ({run.result.failure_analyses.length})
                      </span>
                      {run.result.failure_analyses.map((fa) => (
                        <div
                          key={fa.analysis_id}
                          className="p-2 bg-bg-secondary border border-border rounded text-xs font-mono flex flex-col gap-1"
                        >
                          <div className="flex items-center gap-2 flex-wrap">
                            <Badge variant={fa.repair_appropriate ? 'yellow' : 'red'} size="sm">
                              {String(fa.category || 'unknown').toUpperCase()}
                            </Badge>
                            <span className="text-[11px] text-text-secondary">
                              {fa.repair_appropriate ? 'Repairable' : 'Non-repairable'}
                            </span>
                          </div>
                          {fa.confirmed_root_cause && (
                            <p className="text-[11px] text-text-primary">{fa.confirmed_root_cause}</p>
                          )}
                          {fa.non_repairable_reason && (
                            <p className="text-[11px] text-status-danger">{fa.non_repairable_reason}</p>
                          )}
                        </div>
                      ))}
                    </div>
                  )}

                  {Array.isArray(run.result.repair_attempts) && run.result.repair_attempts.length > 0 && (
                    <div className="flex flex-col gap-1.5">
                      <span className="text-[10px] font-mono font-bold uppercase text-text-secondary">
                        Repair Attempts ({run.result.repair_attempts.length}/{run.result.max_repair_attempts ?? 2})
                      </span>
                      {run.result.repair_attempts.map((att) => (
                        <div
                          key={`${att.attempt_number}-${att.repair_artifact_id}`}
                          className="p-2 bg-bg-secondary border border-border rounded text-xs font-mono flex items-center justify-between gap-2 flex-wrap"
                        >
                          <div className="flex items-center gap-2 flex-wrap">
                            <span className="font-bold text-accent-primary">Attempt #{att.attempt_number}</span>
                            <Badge variant="default" size="sm">
                              {String(att.status || 'proposed').toUpperCase()}
                            </Badge>
                            <Badge
                              variant={
                                att.approval_status === 'approved'
                                  ? 'green'
                                  : att.approval_status === 'rejected'
                                  ? 'red'
                                  : 'yellow'
                              }
                              size="sm"
                            >
                              APPROVAL: {String(att.approval_status || 'not_required').toUpperCase()}
                            </Badge>
                          </div>
                          {att.summary && <span className="text-[11px] text-text-secondary">{att.summary}</span>}
                        </div>
                      ))}
                    </div>
                  )}

                  {run.result.repair_stop_reason && (
                    <p className="text-[11px] font-mono text-status-warning">
                      Stop Reason: {run.result.repair_stop_reason}
                    </p>
                  )}
                </div>
              )}

            <div className="p-4 bg-surface-elevated border border-border rounded flex flex-col gap-3">
              <div className="flex items-center justify-between gap-2 flex-wrap">
                <span className="text-xs font-mono font-bold uppercase tracking-wider text-text-secondary">
                  Disposable Docker Sandbox Containers ({sandboxExecutions.length})
                </span>
                <span className="text-[11px] font-mono text-text-secondary">
                  NON-ROOT · CAP_DROP=ALL · READ-ONLY ROOTFS · NETWORK=NONE
                </span>
              </div>
              {sandboxExecutions.length === 0 ? (
                <p className="text-xs font-mono text-text-secondary">
                  No isolated sandbox container executions recorded for this run yet.
                </p>
              ) : (
                <div className="flex flex-col gap-3">
                  {sandboxExecutions.map((sx) => {
                    const tr =
                      sx.test_report &&
                      typeof sx.test_report === 'object' &&
                      Object.keys(sx.test_report).length > 0
                        ? sx.test_report
                        : null;
                    const reportStatus = tr?.report_status || null;
                    const hasFailures = (tr?.failed_tests || 0) > 0 || (tr?.error_count || 0) > 0;
                    const reportBadgeVariant =
                      reportStatus === 'parsed'
                        ? hasFailures
                          ? 'red'
                          : 'green'
                        : reportStatus === 'unavailable'
                        ? 'default'
                        : 'yellow';
                    const execKey = sx.execution_id || sx.id || 'sbx';

                    return (
                      <div
                        key={execKey}
                        className="p-3 bg-bg-secondary border border-border rounded flex flex-col gap-2.5 text-xs font-mono"
                      >
                        <div className="flex items-center justify-between gap-2 flex-wrap">
                          <div className="flex items-center gap-2 flex-wrap">
                            <span className="font-bold text-accent-primary">
                              {sx.runtime_profile?.toUpperCase()} / {sx.command_profile}
                            </span>
                            <Badge
                              variant={
                                sx.status === 'succeeded'
                                  ? 'green'
                                  : sx.status === 'running' || sx.status === 'creating'
                                  ? 'cyan'
                                  : sx.status === 'timed_out'
                                  ? 'yellow'
                                  : 'red'
                              }
                              size="sm"
                            >
                              {String(sx.status).toUpperCase()}
                            </Badge>
                            <Badge variant={sx.cleanup_status === 'cleaned' ? 'default' : 'yellow'} size="sm">
                              CLEANUP: {String(sx.cleanup_status).toUpperCase()}
                            </Badge>
                            {reportStatus && (
                              <Badge variant={reportBadgeVariant} size="sm">
                                REPORT: {String(reportStatus).toUpperCase()}
                              </Badge>
                            )}
                            {tr?.truncated && (
                              <Badge variant="yellow" size="sm">
                                REPORT TRUNCATED
                              </Badge>
                            )}
                            {(sx.truncated_stdout || sx.truncated_stderr) && (
                              <Badge variant="yellow" size="sm">
                                LOGS TRUNCATED
                              </Badge>
                            )}
                          </div>
                          <div className="flex items-center gap-3 text-text-secondary">
                            <span>exit={sx.exit_code ?? '—'}</span>
                            <span>
                              {tr?.duration_seconds != null
                                ? `${Number(tr.duration_seconds).toFixed(2)}s`
                                : sx.duration_ms != null
                                ? `${Number(sx.duration_ms).toFixed(0)}ms`
                                : '—'}
                            </span>
                          </div>
                        </div>

                        {tr && (
                          <div
                            className="p-2.5 bg-surface-elevated border border-border rounded flex flex-col gap-2"
                            data-testid="sandbox-structured-report"
                          >
                            {reportStatus === 'parsed' ? (
                              <div className="grid grid-cols-2 sm:grid-cols-6 gap-2 text-[11px]">
                                <div className="flex flex-col">
                                  <span className="text-[10px] text-text-secondary uppercase">Framework</span>
                                  <span className="font-bold text-text-primary">{tr.framework || sx.command_profile}</span>
                                </div>
                                <div className="flex flex-col">
                                  <span className="text-[10px] text-text-secondary uppercase">Total</span>
                                  <span className="font-bold text-text-primary">{tr.total_tests ?? '—'}</span>
                                </div>
                                <div className="flex flex-col">
                                  <span className="text-[10px] text-text-secondary uppercase">Passed</span>
                                  <span className="font-bold text-status-success">{tr.passed_tests ?? 0}</span>
                                </div>
                                <div className="flex flex-col">
                                  <span className="text-[10px] text-text-secondary uppercase">Failed</span>
                                  <span className={`font-bold ${(tr.failed_tests || 0) > 0 ? 'text-status-danger' : 'text-text-primary'}`}>
                                    {tr.failed_tests ?? 0}
                                  </span>
                                </div>
                                <div className="flex flex-col">
                                  <span className="text-[10px] text-text-secondary uppercase">Skipped</span>
                                  <span className={`font-bold ${(tr.skipped_tests || 0) > 0 ? 'text-status-warning' : 'text-text-primary'}`}>
                                    {tr.skipped_tests ?? 0}
                                  </span>
                                </div>
                                <div className="flex flex-col">
                                  <span className="text-[10px] text-text-secondary uppercase">Errors</span>
                                  <span className={`font-bold ${(tr.error_count || 0) > 0 ? 'text-status-danger' : 'text-text-primary'}`}>
                                    {tr.error_count ?? 0}
                                  </span>
                                </div>
                              </div>
                            ) : (
                              <p className="text-[11px] text-text-secondary">
                                Structured test report unavailable ({String(reportStatus)}
                                {tr.parse_error ? `: ${tr.parse_error}` : ''}). Raw output remains available below.
                              </p>
                            )}

                            {Array.isArray(tr.failures) && tr.failures.length > 0 && (
                              <div className="flex flex-col gap-1.5 pt-1 border-t border-border">
                                <span className="text-[10px] font-bold uppercase text-status-danger">
                                  Failed Tests ({tr.failures.length})
                                </span>
                                {tr.failures.map((failure, idx) => {
                                  const failureKey = `${execKey}-${idx}`;
                                  const isExpanded = Boolean(expandedSandboxFailures[failureKey]);
                                  return (
                                    <div
                                      key={failureKey}
                                      className="p-2 bg-bg-primary border border-status-danger/40 rounded flex flex-col gap-1"
                                    >
                                      <div className="flex items-start justify-between gap-2 flex-wrap">
                                        <div className="flex flex-col gap-0.5">
                                          <div className="flex items-center gap-1.5 flex-wrap">
                                            <span className="font-bold text-status-danger">{failure.test_name}</span>
                                            {failure.error_type && (
                                              <Badge variant="red" size="sm">
                                                {failure.error_type}
                                              </Badge>
                                            )}
                                          </div>
                                          {failure.test_file && (
                                            <span className="text-[10px] text-text-secondary">{failure.test_file}</span>
                                          )}
                                          {failure.message && (
                                            <span className="text-[11px] text-text-primary">{failure.message}</span>
                                          )}
                                        </div>
                                        {failure.traceback && (
                                          <button
                                            type="button"
                                            aria-expanded={isExpanded}
                                            onClick={() =>
                                              setExpandedSandboxFailures((prev) => ({
                                                ...prev,
                                                [failureKey]: !prev[failureKey],
                                              }))
                                            }
                                            className="px-2 py-0.5 text-[10px] uppercase border border-border rounded bg-surface-elevated text-accent-secondary hover:border-accent-secondary"
                                          >
                                            {isExpanded ? 'Hide Details' : 'Show Details'}
                                          </button>
                                        )}
                                      </div>
                                      {isExpanded && failure.traceback && (
                                        <pre className="mt-1 p-2 bg-bg-secondary border border-border rounded overflow-x-auto text-[11px] text-status-danger whitespace-pre-wrap max-h-48">
                                          {failure.traceback}
                                        </pre>
                                      )}
                                    </div>
                                  );
                                })}
                              </div>
                            )}
                          </div>
                        )}

                        <div className="flex flex-wrap gap-1.5 text-[10px] text-text-secondary">
                          {sx.image_ref && (
                            <span className="px-1.5 py-0.5 bg-surface-elevated border border-border rounded">
                              img:{sx.image_ref}
                            </span>
                          )}
                          {sx.security_profile?.seccomp_applied && (
                            <span className="px-1.5 py-0.5 bg-surface-elevated border border-border rounded">
                              seccomp:{sx.security_profile.seccomp_mode}
                            </span>
                          )}
                          {sx.security_profile?.apparmor_applied && (
                            <span className="px-1.5 py-0.5 bg-surface-elevated border border-border rounded">
                              apparmor
                            </span>
                          )}
                          <span className="px-1.5 py-0.5 bg-surface-elevated border border-border rounded">
                            mode:{sx.workspace_mode}
                          </span>
                        </div>
                        {sx.stdout_excerpt && (
                          <pre className="p-2 bg-bg-primary border border-border rounded overflow-x-auto text-[11px] text-text-primary whitespace-pre-wrap max-h-48">
                            {sx.stdout_excerpt}
                          </pre>
                        )}
                        {sx.stderr_excerpt && (
                          <pre className="p-2 bg-bg-primary border border-status-danger/40 rounded overflow-x-auto text-[11px] text-status-danger whitespace-pre-wrap max-h-36">
                            {sx.stderr_excerpt}
                          </pre>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </div>
        )}

        {/* Tab 6: Step 18.7 Developer Review & Controlled Git Delivery */}
        {activeTab === 'delivery' && run?.command === 'coding' && (() => {
          const codingRes = run?.result && typeof run.result === 'object' ? run.result : {};
          const pendingAppr = codingRes.pending_approval && typeof codingRes.pending_approval === 'object' ? codingRes.pending_approval : null;
          const pendingAction = pendingAppr?.action || '';
          const pendingDetails = pendingAppr?.details || {};
          const reviewPkg = codingRes.review_package || null;
          const gitRes = codingRes.git_delivery_result || null;
          const gitOps = Array.isArray(codingRes.git_operations) ? codingRes.git_operations : [];
          const reviewStatus = codingRes.review_status || (pendingAction === 'coding_developer_review' ? 'awaiting_review' : 'pending');
          const deliveryStatus = codingRes.delivery_status || (pendingAction === 'coding_git_delivery_approval' ? 'awaiting_approval' : 'not_started');
          const revNum = codingRes.review_revision || reviewPkg?.revision_number || pendingDetails.revision_number || 0;
          const revDigest = reviewPkg?.review_digest || pendingDetails.review_digest || '';

          const handleReviewSubmit = async (decisionType) => {
            if (!runsApi?.submitRunReview) return;
            setDeliveryActionLoading(true);
            try {
              const comments = reviewCommentText.trim() ? [{ body: reviewCommentText.trim() }] : [];
              await runsApi.submitRunReview(run.id, {
                decision_type: decisionType,
                reason: reviewCommentText.trim(),
                comments,
                delivery_mode: reviewDeliveryMode,
                branch_name: deliveryBranchInput.trim() || pendingDetails.branch_name || undefined,
                commit_message: deliveryCommitMsgInput.trim() || pendingDetails.commit_message || undefined,
              });
              setReviewCommentText('');
              await fetchRun(true);
            } finally {
              setDeliveryActionLoading(false);
            }
          };

          const handleDeliverySubmit = async (approved) => {
            if (!runsApi?.submitRunDelivery) return;
            setDeliveryActionLoading(true);
            try {
              await runsApi.submitRunDelivery(run.id, {
                approved,
                reason: reviewCommentText.trim() || (approved ? 'Git delivery approved' : 'Git delivery rejected'),
                branch_name: deliveryBranchInput.trim() || pendingDetails.branch_name || undefined,
                commit_message: deliveryCommitMsgInput.trim() || pendingDetails.commit_message || undefined,
              });
              await fetchRun(true);
            } finally {
              setDeliveryActionLoading(false);
            }
          };

          return (
            <div className="flex flex-col gap-4" data-testid="tab-content-delivery">
              <div className="p-4 bg-surface-elevated border border-border rounded flex flex-col gap-3" data-testid="coding-review-panel">
                <div className="flex items-center justify-between gap-2 flex-wrap">
                  <span className="text-xs font-mono font-bold uppercase tracking-wider text-text-secondary">
                    Developer Review {revNum > 0 ? `(Revision v${revNum})` : ''}
                  </span>
                  <div className="flex items-center gap-2 flex-wrap">
                    <Badge
                      variant={reviewStatus === 'approved' ? 'green' : reviewStatus === 'rejected' ? 'red' : 'yellow'}
                      size="sm"
                    >
                      REVIEW: {String(reviewStatus).toUpperCase()}
                    </Badge>
                    {revDigest && (
                      <span className="text-[11px] font-mono text-text-secondary">
                        digest:{String(revDigest).slice(0, 12)}
                      </span>
                    )}
                  </div>
                </div>

                {reviewPkg ? (
                  <div className="flex flex-col gap-2 text-xs font-mono">
                    <div className="flex items-center gap-3 flex-wrap text-text-secondary">
                      <span className="text-status-success">+{reviewPkg.added_count ?? 0} added</span>
                      <span className="text-accent-primary">~{reviewPkg.modified_count ?? 0} modified</span>
                      <span className="text-status-danger">-{reviewPkg.deleted_count ?? 0} deleted</span>
                      {reviewPkg.diff_truncated && <Badge variant="yellow" size="sm">DIFF TRUNCATED</Badge>}
                    </div>
                    {reviewPkg.summary && <p className="text-text-primary">{reviewPkg.summary}</p>}
                    {Array.isArray(reviewPkg.changed_files) && reviewPkg.changed_files.map((df) => {
                      const isOpen = Boolean(expandedReviewFiles[df.file_path]);
                      return (
                        <div key={df.file_path} className="p-2 bg-bg-secondary border border-border rounded flex flex-col gap-1.5">
                          <div className="flex items-center justify-between gap-2 flex-wrap">
                            <span className="font-bold text-text-primary">
                              [{String(df.operation).toUpperCase()}] {df.file_path}
                            </span>
                            <div className="flex items-center gap-2">
                              <span className="text-[11px] text-text-secondary">+{df.additions} / -{df.deletions}</span>
                              <button
                                type="button"
                                onClick={() => setExpandedReviewFiles((p) => ({ ...p, [df.file_path]: !p[df.file_path] }))}
                                className="px-2 py-0.5 text-[10px] uppercase border border-border rounded bg-surface-elevated text-accent-secondary"
                              >
                                {isOpen ? 'Hide Diff' : 'Show Diff'}
                              </button>
                            </div>
                          </div>
                          {isOpen && df.unified_diff && (
                            <pre className="p-2 bg-bg-primary border border-border rounded overflow-x-auto text-[11px] whitespace-pre-wrap max-h-64">
                              {df.unified_diff}
                            </pre>
                          )}
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <p className="text-xs font-mono text-text-secondary">
                    {pendingAction === 'coding_developer_review'
                      ? `Review v${revNum} ready for ${Array.isArray(pendingDetails.changed_files) ? pendingDetails.changed_files.length : 0} changed file(s).`
                      : 'Developer review package will appear after functional verification passes.'}
                  </p>
                )}

                {run.status === 'waiting_approval' && pendingAction === 'coding_developer_review' && (
                  <div className="p-3 bg-bg-secondary border border-status-warning/40 rounded flex flex-col gap-2 text-xs font-mono" data-testid="coding-review-actions">
                    <textarea
                      value={reviewCommentText}
                      onChange={(e) => setReviewCommentText(e.target.value)}
                      placeholder="Review comments or change-request feedback..."
                      className="w-full p-2 bg-bg-primary border border-border rounded text-text-primary"
                      rows={2}
                    />
                    <div className="flex items-center gap-2 flex-wrap">
                      <select
                        aria-label="Delivery Mode"
                        value={reviewDeliveryMode}
                        onChange={(e) => setReviewDeliveryMode(e.target.value)}
                        className="p-1.5 bg-bg-primary border border-border rounded text-text-primary"
                      >
                        <option value="review_only">Review Only (No Git Delivery)</option>
                        <option value="commit_only">Commit Only (Local Branch)</option>
                        <option value="push_and_pr">Push Branch &amp; Open PR</option>
                      </select>
                      <Button size="sm" variant="primary" disabled={deliveryActionLoading} onClick={() => handleReviewSubmit('approve')}>
                        Approve Review
                      </Button>
                      <Button size="sm" variant="secondary" disabled={deliveryActionLoading} onClick={() => handleReviewSubmit('request_changes')}>
                        Request Changes
                      </Button>
                      <Button size="sm" variant="danger" disabled={deliveryActionLoading} onClick={() => handleReviewSubmit('reject')}>
                        Reject
                      </Button>
                    </div>
                  </div>
                )}
              </div>

              <div className="p-4 bg-surface-elevated border border-border rounded flex flex-col gap-3" data-testid="coding-delivery-panel">
                <div className="flex items-center justify-between gap-2 flex-wrap">
                  <span className="text-xs font-mono font-bold uppercase tracking-wider text-text-secondary">
                    Controlled Git Delivery
                  </span>
                  <div className="flex items-center gap-2 flex-wrap">
                    <Badge
                      variant={
                        ['pr_created', 'pushed', 'committed', 'completed', 'review_only'].includes(deliveryStatus)
                          ? 'green'
                          : ['conflict', 'failed', 'rejected'].includes(deliveryStatus)
                          ? 'red'
                          : 'yellow'
                      }
                      size="sm"
                    >
                      DELIVERY: {String(deliveryStatus).toUpperCase()}
                    </Badge>
                    {gitRes?.push_status && (
                      <Badge variant={gitRes.push_status === 'pushed' ? 'green' : 'default'} size="sm">
                        PUSH: {String(gitRes.push_status).toUpperCase()}
                      </Badge>
                    )}
                  </div>
                </div>

                {gitRes && (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-xs font-mono">
                    <div><span className="text-text-secondary">Branch:</span> {gitRes.branch_name || '—'}</div>
                    <div><span className="text-text-secondary">Commit SHA:</span> {gitRes.commit_sha ? gitRes.commit_sha.slice(0, 12) : '—'}</div>
                    {gitRes.pr_url && (
                      <div className="sm:col-span-2">
                        <span className="text-text-secondary">Pull Request:</span>{' '}
                        <a href={gitRes.pr_url} target="_blank" rel="noreferrer" className="text-accent-primary underline">
                          #{gitRes.pr_number} ({gitRes.pr_url})
                        </a>
                      </div>
                    )}
                  </div>
                )}

                {gitRes?.conflict && (
                  <Alert variant="danger" title={`GIT CONFLICT: ${gitRes.conflict.conflict_type}`}>
                    <p className="text-xs font-mono">{gitRes.conflict.message}</p>
                  </Alert>
                )}

                {gitOps.length > 0 && (
                  <div className="flex flex-col gap-1 text-xs font-mono">
                    {gitOps.map((op) => (
                      <div key={op.operation_id} className="flex items-center justify-between p-1.5 bg-bg-secondary border border-border rounded">
                        <span>{String(op.action).toUpperCase()}</span>
                        <Badge variant={op.status === 'succeeded' ? 'green' : 'red'} size="sm">
                          {String(op.status).toUpperCase()}
                        </Badge>
                      </div>
                    ))}
                  </div>
                )}

                {run.status === 'waiting_approval' && pendingAction === 'coding_git_delivery_approval' && (
                  <div className="p-3 bg-bg-secondary border border-status-warning/40 rounded flex flex-col gap-2 text-xs font-mono" data-testid="coding-delivery-actions">
                    <input
                      type="text"
                      value={deliveryBranchInput || pendingDetails.branch_name || ''}
                      onChange={(e) => setDeliveryBranchInput(e.target.value)}
                      placeholder="Delivery branch name (e.g. nex/feature-123)"
                      className="p-1.5 bg-bg-primary border border-border rounded text-text-primary"
                    />
                    <textarea
                      value={deliveryCommitMsgInput || pendingDetails.commit_message || ''}
                      onChange={(e) => setDeliveryCommitMsgInput(e.target.value)}
                      placeholder="Commit message..."
                      className="p-1.5 bg-bg-primary border border-border rounded text-text-primary"
                      rows={2}
                    />
                    <div className="flex items-center gap-2">
                      <Button size="sm" variant="primary" disabled={deliveryActionLoading} onClick={() => handleDeliverySubmit(true)}>
                        Approve Git Delivery
                      </Button>
                      <Button size="sm" variant="danger" disabled={deliveryActionLoading} onClick={() => handleDeliverySubmit(false)}>
                        Reject Delivery
                      </Button>
                    </div>
                  </div>
                )}
              </div>
            </div>
          );
        })()}

        {/* Tab 7: Failure & Diagnostics */}
        {activeTab === 'diagnostics' && (
          <div className="flex flex-col gap-4" data-testid="tab-content-diagnostics">
            <Alert variant="danger" title="AGENT RUN FAILURE DIAGNOSTICS">
              <div className="flex flex-col gap-2 mt-1">
                <div className="flex items-center gap-2">
                  <span className="text-xs font-mono font-bold text-text-primary uppercase">ERROR CODE:</span>
                  <Badge variant="red" size="sm">
                    {run.error?.code || 'EXECUTION_FAILURE'}
                  </Badge>
                </div>
                <div className="flex flex-col gap-1">
                  <span className="text-xs font-mono font-bold text-text-primary uppercase">DIAGNOSTIC MESSAGE:</span>
                  <pre className="text-xs font-mono text-status-danger bg-bg-primary p-3 rounded border border-border overflow-x-auto whitespace-pre-wrap">
                    {typeof run.error === 'string'
                      ? run.error
                      : run.error?.message || JSON.stringify(run.error, null, 2) || 'Execution terminated unexpectedly.'}
                  </pre>
                </div>
              </div>
            </Alert>

            {/* Diagnostic Advice */}
            <div className="p-4 bg-surface-elevated border border-border rounded flex flex-col gap-3">
              <span className="text-xs font-mono font-bold uppercase tracking-wider text-text-secondary">
                Recommended Troubleshooting Actions
              </span>
              <ul className="flex flex-col gap-2 text-xs font-sans text-text-primary">
                <li className="flex items-start gap-2">
                  <span className="text-accent-primary font-bold font-mono">1.</span>
                  <span>Inspect the real-time event log on the <strong>Execution Timeline</strong> tab to review the last executed node and warnings.</span>
                </li>
                <li className="flex items-start gap-2">
                  <span className="text-accent-primary font-bold font-mono">2.</span>
                  <span>Verify that target repository paths exist and do not violate path traversal constraints.</span>
                </li>
                <li className="flex items-start gap-2">
                  <span className="text-accent-primary font-bold font-mono">3.</span>
                  <span>If testing locally via CLI, verify valid credentials via <code>nex auth whoami</code>.</span>
                </li>
              </ul>
            </div>
          </div>
        )}
      </div>

      {/* ── Cancel Confirmation Dialog ── */}
      <ConfirmDialog
        isOpen={cancelDialogOpen}
        title="CANCEL AGENT RUN?"
        description={`This will request immediate cancellation of run '${run.id.slice(0, 8)}'. The run will be stopped safely at the next checkpoint.`}
        confirmText={cancelLoading ? 'CANCELLING...' : 'YES, CANCEL RUN'}
        variant="danger"
        onConfirm={handleCancel}
        onClose={() => {
          setCancelDialogOpen(false);
          setCancelError(null);
        }}
        isLoading={cancelLoading}
      />
    </div>
  );
}

export default RunDetailPage;
