import React, { useState, useEffect, useCallback, useMemo } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import PageHeader from '@/layouts/PageHeader';
import Breadcrumb from '@/layouts/Breadcrumb';
import Badge from '@/components/ui/Badge';
import Button from '@/components/ui/Button';
import Skeleton from '@/components/ui/Skeleton';
import EmptyState from '@/components/feedback/EmptyState';
import Alert from '@/components/feedback/Alert';
import Modal from '@/components/ui/Modal';
import Input from '@/components/ui/Input';
import Select from '@/components/ui/Select';
import Textarea from '@/components/ui/Textarea';
import ConfirmDialog from '@/components/ui/ConfirmDialog';
import { Table, TableHeader, TableBody, TableRow, TableHead, TableCell } from '@/components/ui/Table';
import { runsApi } from '@/services/runsApi';
import {
  Cpu,
  Terminal,
  RefreshCw,
  Sparkles,
  Play,
  Code2,
  FileCheck,
  Plus,
  Ban,
  Eye,
  ChevronLeft,
  ChevronRight,
  Search,
  X,
  Layers,
  FolderGit2,
} from 'lucide-react';

const COMMAND_OPTIONS = [
  { value: 'inspect', label: 'INSPECT (Codebase Analysis)' },
  { value: 'review', label: 'REVIEW (Diff & PR Review)' },
  { value: 'fix', label: 'FIX (Issue Remediation)' },
  { value: 'test', label: 'TEST (Test Execution & Fixes)' },
  { value: 'security', label: 'SECURITY (Vulnerability Scan)' },
];

const STATUS_FILTER_OPTIONS = [
  { value: '', label: 'ALL STATUSES' },
  { value: 'queued', label: 'QUEUED' },
  { value: 'running', label: 'RUNNING' },
  { value: 'waiting_approval', label: 'WAITING APPROVAL' },
  { value: 'completed', label: 'COMPLETED' },
  { value: 'failed', label: 'FAILED' },
  { value: 'cancelled', label: 'CANCELLED' },
];

const COMMAND_FILTER_OPTIONS = [
  { value: '', label: 'ALL COMMANDS' },
  { value: 'inspect', label: 'INSPECT' },
  { value: 'review', label: 'REVIEW' },
  { value: 'fix', label: 'FIX' },
  { value: 'test', label: 'TEST' },
  { value: 'security', label: 'SECURITY' },
];

export function RunsPage() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();

  // URL state synchronization
  const initialStatus = searchParams.get('status') || '';
  const initialCommand = searchParams.get('command') || '';
  const initialSearch = searchParams.get('search') || '';

  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [runs, setRuns] = useState([]);
  const [totalRuns, setTotalRuns] = useState(0);
  const [backendReady, setBackendReady] = useState(true);
  const [error, setError] = useState(null);

  // Filters & Search State
  const [statusFilter, setStatusFilter] = useState(initialStatus);
  const [commandFilter, setCommandFilter] = useState(initialCommand);
  const [searchQuery, setSearchQuery] = useState(initialSearch);
  const [nextCursor, setNextCursor] = useState(null);
  const [prevCursor, setPrevCursor] = useState(null);

  // Real Backend Aggregate Summary Metrics
  const [metrics, setMetrics] = useState({
    total: 0,
    running: 0,
    completed: 0,
    failed: 0,
    cancelled: 0,
    queued: 0,
    waiting_approval: 0,
  });

  // Creation Modal State
  const [isCreateOpen, setIsCreateOpen] = useState(false);
  const [createCommand, setCreateCommand] = useState('inspect');
  const [createTaskDescription, setCreateTaskDescription] = useState('');
  const [createTargetPath, setCreateTargetPath] = useState('');
  const [createAutoDispatch, setCreateAutoDispatch] = useState(false);
  const [createLoading, setCreateLoading] = useState(false);
  const [createError, setCreateError] = useState(null);

  // Dispatch State
  const [dispatchingId, setDispatchingId] = useState(null);

  // Cancellation State
  const [runToCancel, setRunToCancel] = useState(null);
  const [cancelLoading, setCancelLoading] = useState(false);

  // Synchronize filter state into URL parameters
  const updateFilters = useCallback(
    (newStatus, newCommand, newSearch) => {
      setStatusFilter(newStatus);
      setCommandFilter(newCommand);
      setSearchQuery(newSearch);
      const params = {};
      if (newStatus) params.status = newStatus;
      if (newCommand) params.command = newCommand;
      if (newSearch) params.search = newSearch;
      setSearchParams(params, { replace: true });
    },
    [setSearchParams],
  );

  // Fetch real backend metrics
  const fetchMetrics = useCallback(async () => {
    try {
      const data = await runsApi.getRunMetrics();
      if (data && typeof data === 'object') {
        setMetrics(data);
      }
    } catch {
      // Non-blocking fallback
    }
  }, []);

  const fetchRuns = useCallback(
    async (targetUrl = null, isRefresh = false) => {
      if (isRefresh) {
        setRefreshing(true);
      } else {
        setLoading(true);
      }
      setError(null);

      try {
        const params = targetUrl || {
          status: statusFilter || undefined,
          command: commandFilter || undefined,
        };
        const [res] = await Promise.all([runsApi.getRuns(params), fetchMetrics()]);
        setRuns(res.results || []);
        setTotalRuns(res.count || (res.results ? res.results.length : 0));
        setNextCursor(res.next || null);
        setPrevCursor(res.previous || null);
        setBackendReady(res.ready !== false);
      } catch (err) {
        setRuns([]);
        setTotalRuns(0);
        setNextCursor(null);
        setPrevCursor(null);
        if (err?.status === 404 || err?.status === 501) {
          setBackendReady(false);
        } else {
          setError(err?.message || 'Failed to communicate with Agent Runs service');
        }
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [statusFilter, commandFilter, fetchMetrics],
  );

  useEffect(() => {
    fetchRuns(null, false);
  }, [fetchRuns]);

  // Handle run creation
  const handleCreateRun = async (e) => {
    e.preventDefault();
    setCreateLoading(true);
    setCreateError(null);

    try {
      const payload = {
        command: createCommand,
      };
      if (createTaskDescription.trim()) {
        payload.task_description = createTaskDescription.trim();
      }
      if (createTargetPath.trim()) {
        payload.target_path = createTargetPath.trim();
      }
      if (createAutoDispatch) {
        payload.auto_dispatch = true;
      }

      await runsApi.createRun(payload);
      setIsCreateOpen(false);
      setCreateTaskDescription('');
      setCreateTargetPath('');
      setCreateAutoDispatch(false);
      fetchRuns(null, true);
    } catch (err) {
      setCreateError(err?.message || 'Failed to initialize agent execution run');
    } finally {
      setCreateLoading(false);
    }
  };

  // Handle run dispatch
  const handleDispatchRun = async (runId) => {
    setDispatchingId(runId);
    try {
      await runsApi.dispatchRun(runId);
      await fetchRuns(null, true);
    } catch (err) {
      setError(err?.data?.error?.message || err?.message || 'Failed to dispatch run');
    } finally {
      setDispatchingId(null);
    }
  };

  // Handle run cancellation confirmation
  const handleConfirmCancel = async () => {
    if (!runToCancel) return;
    setCancelLoading(true);
    try {
      await runsApi.cancelRun(runToCancel.id);
      setRunToCancel(null);
      await fetchRuns(null, true);
    } catch (err) {
      setError(err?.data?.error?.message || err?.message || 'Failed to cancel run');
      setRunToCancel(null);
    } finally {
      setCancelLoading(false);
    }
  };

  // Open run detail — navigate to dedicated page
  const handleOpenDetail = (runId) => {
    navigate(`/runs/${runId}`);
  };

  const getStatusBadge = (status) => {
    const s = (status || 'UNKNOWN').toUpperCase();
    switch (s) {
      case 'QUEUED':
        return <Badge variant="cyan" size="sm" dot>QUEUED</Badge>;
      case 'RUNNING':
        return <Badge variant="accent" size="sm" dot>RUNNING</Badge>;
      case 'WAITING_APPROVAL':
        return <Badge variant="warning" size="sm" dot>WAITING APPROVAL</Badge>;
      case 'COMPLETED':
        return <Badge variant="green" size="sm">COMPLETED</Badge>;
      case 'FAILED':
        return <Badge variant="red" size="sm">FAILED</Badge>;
      case 'CANCELLED':
        return <Badge variant="default" size="sm">CANCELLED</Badge>;
      default:
        return <Badge variant="default" size="sm">{s}</Badge>;
    }
  };

  const getCommandBadge = (command) => {
    const c = (command || 'UNKNOWN').toUpperCase();
    switch (c) {
      case 'INSPECT':
        return <Badge variant="cyan" size="sm">INSPECT</Badge>;
      case 'REVIEW':
        return <Badge variant="accent" size="sm">REVIEW</Badge>;
      case 'FIX':
        return <Badge variant="green" size="sm">FIX</Badge>;
      case 'TEST':
        return <Badge variant="warning" size="sm">TEST</Badge>;
      case 'SECURITY':
        return <Badge variant="red" size="sm">SECURITY</Badge>;
      default:
        return <Badge variant="default" size="sm">{c}</Badge>;
    }
  };

  // Client-side search filtering across run id, task description, scope, and repo
  const displayedRuns = useMemo(() => {
    if (!searchQuery.trim()) return runs;
    const q = searchQuery.toLowerCase().trim();
    return runs.filter((r) => {
      const idMatch = (r.id || '').toLowerCase().includes(q);
      const descMatch = (r.task_description || '').toLowerCase().includes(q);
      const scopeMatch = (r.target_path || '').toLowerCase().includes(q);
      const repoMatch = (r.repository_full_name || '').toLowerCase().includes(q);
      return idMatch || descMatch || scopeMatch || repoMatch;
    });
  }, [runs, searchQuery]);

  return (
    <div className="flex flex-col gap-6 p-4 sm:p-6" data-testid="runs-dashboard">
      <Breadcrumb items={[{ label: 'DASHBOARD', href: '/' }, { label: 'RUNS' }]} />

      <PageHeader
        title={
          <div className="flex items-center gap-3">
            <Cpu className="w-6 h-6 text-accent-primary" />
            <span>AGENT EXECUTION RUNS</span>
            <Badge variant="cyan" size="sm">
              PHASE 7 ENGINE
            </Badge>
          </div>
        }
        description="Monitor, inspect, and review autonomous AI engineering workflows, live SSE telemetry, and generated inspection reports."
        actions={
          <div className="flex items-center gap-3">
            <Button
              variant="ghost"
              size="sm"
              onClick={() => fetchRuns(null, true)}
              disabled={loading || refreshing}
              leftIcon={<RefreshCw className={`w-3.5 h-3.5 ${refreshing ? 'animate-spin' : ''}`} />}
            >
              {refreshing ? 'Syncing...' : 'Sync Runs'}
            </Button>
            <Button
              variant="cyan"
              size="sm"
              onClick={() => setIsCreateOpen(true)}
              leftIcon={<Plus className="w-3.5 h-3.5" />}
            >
              New Run
            </Button>
          </div>
        }
      />

      {/* Backend Readiness Alert */}
      {!backendReady && (
        <Alert variant="warning" title="CORE AGENT RUNTIME DISCONNECTED">
          The Agent Runs API gateway is currently unmounted or undergoing cold restart. Showing safe offline state.
        </Alert>
      )}

      {/* Error Alert */}
      {error && (
        <Alert variant="danger" title="RUNS COMMUNICATION FAILURE">
          {error}
          <div className="mt-2">
            <Button variant="outline" size="sm" onClick={() => fetchRuns(null, true)}>
              <RefreshCw className="w-3 h-3 mr-1.5" />
              RETRY
            </Button>
          </div>
        </Alert>
      )}

      {/* Real Backend Summary Metrics Strip (Clickable to Filter) */}
      <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-6 gap-3" data-testid="summary-metrics-strip">
        <button
          type="button"
          onClick={() => updateFilters('', commandFilter, searchQuery)}
          className={`bg-surface-elevated border p-3 rounded flex flex-col gap-1 text-left transition-all ${
            statusFilter === '' ? 'border-accent-primary ring-1 ring-accent-primary' : 'border-border hover:border-text-secondary'
          }`}
          data-testid="metric-total"
        >
          <div className="flex items-center justify-between text-text-secondary text-[11px] font-mono">
            <span>TOTAL RUNS</span>
            <Layers className="w-3 h-3 text-accent-highlight" />
          </div>
          <span className="text-xl font-mono font-bold text-text-primary">{metrics.total}</span>
        </button>

        <button
          type="button"
          onClick={() => updateFilters(statusFilter === 'running' ? '' : 'running', commandFilter, searchQuery)}
          className={`bg-surface-elevated border p-3 rounded flex flex-col gap-1 text-left transition-all ${
            statusFilter === 'running' ? 'border-accent-primary ring-1 ring-accent-primary' : 'border-border hover:border-text-secondary'
          }`}
          data-testid="metric-running"
        >
          <div className="flex items-center justify-between text-text-secondary text-[11px] font-mono">
            <span>RUNNING</span>
            <span className="w-2 h-2 rounded-full bg-accent-primary animate-pulse" />
          </div>
          <span className="text-xl font-mono font-bold text-accent-highlight">{metrics.running}</span>
        </button>

        <button
          type="button"
          onClick={() => updateFilters(statusFilter === 'completed' ? '' : 'completed', commandFilter, searchQuery)}
          className={`bg-surface-elevated border p-3 rounded flex flex-col gap-1 text-left transition-all ${
            statusFilter === 'completed' ? 'border-status-success ring-1 ring-status-success' : 'border-border hover:border-text-secondary'
          }`}
          data-testid="metric-completed"
        >
          <div className="flex items-center justify-between text-text-secondary text-[11px] font-mono">
            <span>COMPLETED</span>
            <span className="w-2 h-2 rounded-full bg-status-success" />
          </div>
          <span className="text-xl font-mono font-bold text-status-success">{metrics.completed}</span>
        </button>

        <button
          type="button"
          onClick={() => updateFilters(statusFilter === 'failed' ? '' : 'failed', commandFilter, searchQuery)}
          className={`bg-surface-elevated border p-3 rounded flex flex-col gap-1 text-left transition-all ${
            statusFilter === 'failed' ? 'border-status-danger ring-1 ring-status-danger' : 'border-border hover:border-text-secondary'
          }`}
          data-testid="metric-failed"
        >
          <div className="flex items-center justify-between text-text-secondary text-[11px] font-mono">
            <span>FAILED</span>
            <span className="w-2 h-2 rounded-full bg-status-danger" />
          </div>
          <span className="text-xl font-mono font-bold text-status-danger">{metrics.failed}</span>
        </button>

        <button
          type="button"
          onClick={() => updateFilters(statusFilter === 'cancelled' ? '' : 'cancelled', commandFilter, searchQuery)}
          className={`bg-surface-elevated border p-3 rounded flex flex-col gap-1 text-left transition-all ${
            statusFilter === 'cancelled' ? 'border-text-secondary ring-1 ring-text-secondary' : 'border-border hover:border-text-secondary'
          }`}
          data-testid="metric-cancelled"
        >
          <div className="flex items-center justify-between text-text-secondary text-[11px] font-mono">
            <span>CANCELLED</span>
            <span className="w-2 h-2 rounded-full bg-text-secondary" />
          </div>
          <span className="text-xl font-mono font-bold text-text-secondary">{metrics.cancelled}</span>
        </button>

        <button
          type="button"
          onClick={() => updateFilters(statusFilter === 'queued' ? '' : 'queued', commandFilter, searchQuery)}
          className={`bg-surface-elevated border p-3 rounded flex flex-col gap-1 text-left transition-all ${
            statusFilter === 'queued' ? 'border-accent-secondary ring-1 ring-accent-secondary' : 'border-border hover:border-text-secondary'
          }`}
          data-testid="metric-queued"
        >
          <div className="flex items-center justify-between text-text-secondary text-[11px] font-mono">
            <span>QUEUED</span>
            <span className="w-2 h-2 rounded-full bg-accent-secondary" />
          </div>
          <span className="text-xl font-mono font-bold text-text-primary">{metrics.queued}</span>
        </button>
      </div>

      {/* CLI Workflow Integration Guide */}
      <div className="bg-surface-elevated border border-border rounded p-5 flex flex-col gap-4">
        <div className="flex items-center gap-2 border-b border-border pb-3">
          <Terminal className="w-4 h-4 text-accent-secondary" />
          <h3 className="text-sm font-display font-bold uppercase tracking-wider text-text-primary">
            AUTONOMOUS WORKFLOW EXECUTION VIA CLI
          </h3>
        </div>

        <p className="text-xs font-mono text-text-secondary leading-relaxed">
          NEX agents operate locally on developer workstations to execute the 5-stage pipeline:
          <span className="text-accent-highlight font-semibold"> Understand → Plan → Build → Verify → Ship</span>.
          Trigger autonomous agent tasks directly using the NEX CLI:
        </p>

        <div className="grid grid-cols-1 md:grid-cols-3 gap-3 pt-1">
          <div className="p-3 bg-bg-secondary border border-border rounded flex flex-col gap-2">
            <div className="flex items-center gap-2 text-text-primary">
              <Code2 className="w-4 h-4 text-accent-primary" />
              <span className="text-xs font-mono font-bold">TASK EXECUTION</span>
            </div>
            <code className="text-xs font-mono text-accent-highlight bg-surface-elevated px-2 py-1 rounded border border-border">
              nex fix &quot;&lt;task-prompt&gt;&quot;
            </code>
            <p className="text-[11px] font-mono text-text-secondary">
              Analyzes codebase, formulates multi-step plan, applies safe diffs, and runs local test suite.
            </p>
          </div>

          <div className="p-3 bg-bg-secondary border border-border rounded flex flex-col gap-2">
            <div className="flex items-center gap-2 text-text-primary">
              <FileCheck className="w-4 h-4 text-accent-secondary" />
              <span className="text-xs font-mono font-bold">CODE REVIEW</span>
            </div>
            <code className="text-xs font-mono text-accent-highlight bg-surface-elevated px-2 py-1 rounded border border-border">
              nex review
            </code>
            <p className="text-[11px] font-mono text-text-secondary">
              Inspects uncommitted changes or branch diffs for security vulnerabilities, style, and regressions.
            </p>
          </div>

          <div className="p-3 bg-bg-secondary border border-border rounded flex flex-col gap-2">
            <div className="flex items-center gap-2 text-text-primary">
              <Sparkles className="w-4 h-4 text-status-success" />
              <span className="text-xs font-mono font-bold">INSPECTION WORKFLOW</span>
            </div>
            <code className="text-xs font-mono text-accent-highlight bg-surface-elevated px-2 py-1 rounded border border-border">
              nex inspect --path apps/backend
            </code>
            <p className="text-[11px] font-mono text-text-secondary">
              12-node LangGraph inspection analyzing architecture, frameworks, findings, and maintainability.
            </p>
          </div>
        </div>
      </div>

      {/* Filter and Control Bar (URL-Synchronized) */}
      <div className="bg-surface-elevated border border-border p-4 rounded flex flex-wrap items-center justify-between gap-4">
        <div className="flex flex-wrap items-center gap-3 flex-1 min-w-[280px]">
          {/* Search Input */}
          <div className="relative w-64">
            <Search className="w-3.5 h-3.5 absolute left-3 top-1/2 -translate-y-1/2 text-text-secondary" />
            <input
              type="text"
              placeholder="Search by ID, scope, task..."
              value={searchQuery}
              onChange={(e) => updateFilters(statusFilter, commandFilter, e.target.value)}
              className="w-full bg-bg-secondary border border-border rounded pl-8 pr-8 py-1.5 text-xs font-mono text-text-primary placeholder:text-text-secondary/50 focus:outline-none focus:border-accent-primary"
              aria-label="Search runs"
            />
            {searchQuery && (
              <button
                type="button"
                onClick={() => updateFilters(statusFilter, commandFilter, '')}
                className="absolute right-2.5 top-1/2 -translate-y-1/2 text-text-secondary hover:text-text-primary"
                aria-label="Clear search"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            )}
          </div>

          {/* Status Filter */}
          <div className="w-44">
            <Select
              options={STATUS_FILTER_OPTIONS}
              value={statusFilter}
              onChange={(e) => updateFilters(e.target.value, commandFilter, searchQuery)}
              aria-label="Filter runs by status"
            />
          </div>

          {/* Command Filter */}
          <div className="w-44">
            <Select
              options={COMMAND_FILTER_OPTIONS}
              value={commandFilter}
              onChange={(e) => updateFilters(statusFilter, e.target.value, searchQuery)}
              aria-label="Filter runs by command"
            />
          </div>

          {/* Reset Filters button */}
          {(statusFilter || commandFilter || searchQuery) && (
            <Button
              variant="ghost"
              size="sm"
              onClick={() => updateFilters('', '', '')}
              leftIcon={<X className="w-3 h-3" />}
            >
              Clear Filters
            </Button>
          )}
        </div>

        {/* Cursor Pagination Controls */}
        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            leftIcon={<ChevronLeft className="w-3.5 h-3.5" />}
            disabled={!prevCursor || loading}
            onClick={() => prevCursor && fetchRuns(prevCursor)}
          >
            Previous
          </Button>
          <Button
            variant="outline"
            size="sm"
            rightIcon={<ChevronRight className="w-3.5 h-3.5" />}
            disabled={!nextCursor || loading}
            onClick={() => nextCursor && fetchRuns(nextCursor)}
          >
            Next
          </Button>
        </div>
      </div>

      {/* Main Content Area */}
      {loading && !refreshing ? (
        <div className="space-y-3">
          <Skeleton className="h-10 w-full" />
          <Skeleton className="h-16 w-full" />
          <Skeleton className="h-16 w-full" />
          <Skeleton className="h-16 w-full" />
        </div>
      ) : displayedRuns.length === 0 ? (
        <EmptyState
          title={statusFilter || commandFilter || searchQuery ? 'NO RUNS MATCHED FILTERS' : 'NO AGENT RUNS RECORDED'}
          description={
            statusFilter || commandFilter || searchQuery
              ? 'No agent runs matched the selected filters. Try clearing status, command, or search filters.'
              : 'Autonomous agent execution cycles will stream here as tasks are dispatched from the CLI, Web UI, or API Gateway.'
          }
          action={
            statusFilter || commandFilter || searchQuery ? (
              <Button variant="outline" size="sm" onClick={() => updateFilters('', '', '')}>
                Clear All Filters
              </Button>
            ) : null
          }
        />
      ) : (
        <div className="border border-border rounded overflow-hidden">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>RUN ID</TableHead>
                <TableHead>COMMAND</TableHead>
                <TableHead>SCOPE / TARGET</TableHead>
                <TableHead>REPOSITORY</TableHead>
                <TableHead>TASK DESCRIPTION</TableHead>
                <TableHead>STATUS</TableHead>
                <TableHead>DURATION</TableHead>
                <TableHead>CREATED AT</TableHead>
                <TableHead className="text-right">ACTIONS</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {displayedRuns.map((run) => (
                <TableRow key={run.id} className="hover:bg-bg-secondary/40 transition-colors">
                  <TableCell className="font-semibold text-text-primary font-mono text-xs">
                    <button
                      type="button"
                      onClick={() => handleOpenDetail(run.id)}
                      className="hover:text-accent-highlight hover:underline text-left font-mono"
                    >
                      {run.id ? run.id.slice(0, 8) : 'N/A'}
                    </button>
                  </TableCell>
                  <TableCell>{getCommandBadge(run.command)}</TableCell>
                  <TableCell className="font-mono text-xs text-text-secondary max-w-[150px] truncate" title={run.target_path || '<workspace root>'}>
                    {run.target_path || '<workspace root>'}
                  </TableCell>
                  <TableCell className="font-mono text-xs text-text-secondary max-w-[150px] truncate" title={run.repository_full_name || 'Local / Workspace'}>
                    {run.repository_full_name ? (
                      <span className="flex items-center gap-1">
                        <FolderGit2 className="w-3 h-3 text-accent-secondary shrink-0" />
                        {run.repository_full_name}
                      </span>
                    ) : (
                      'Local / Workspace'
                    )}
                  </TableCell>
                  <TableCell className="text-text-secondary max-w-xs truncate font-mono text-xs" title={run.task_description || 'Autonomous Agent Task'}>
                    {run.task_description || 'Autonomous Agent Task'}
                  </TableCell>
                  <TableCell>{getStatusBadge(run.status)}</TableCell>
                  <TableCell className="text-text-secondary font-mono text-xs">
                    {run.duration_seconds !== null && run.duration_seconds !== undefined
                      ? `${run.duration_seconds.toFixed(1)}s`
                      : run.duration
                      ? `${run.duration}s`
                      : '—'}
                  </TableCell>
                  <TableCell className="text-text-secondary font-mono text-xs whitespace-nowrap">
                    {run.created_at ? new Date(run.created_at).toLocaleString() : 'N/A'}
                  </TableCell>
                  <TableCell className="text-right">
                    <div className="flex items-center justify-end gap-2">
                      {run.status === 'queued' && (
                        <Button
                          variant="cyan"
                          size="sm"
                          onClick={() => handleDispatchRun(run.id)}
                          disabled={dispatchingId === run.id}
                          isLoading={dispatchingId === run.id}
                          title="Dispatch Run to Runtime"
                          leftIcon={<Play className="w-3.5 h-3.5" />}
                        >
                          Dispatch
                        </Button>
                      )}
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() => handleOpenDetail(run.id)}
                        title="View Run Details"
                        leftIcon={<Eye className="w-3.5 h-3.5" />}
                      >
                        Details
                      </Button>
                      {run.is_cancellable && (
                        <Button
                          variant="danger"
                          size="sm"
                          onClick={() => setRunToCancel(run)}
                          title="Cancel Run"
                          leftIcon={<Ban className="w-3.5 h-3.5" />}
                        >
                          Cancel
                        </Button>
                      )}
                    </div>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}

      {/* Creation Modal */}
      <Modal
        isOpen={isCreateOpen}
        onClose={() => setIsCreateOpen(false)}
        title="DISPATCH AGENT RUN"
        description="Initialize an autonomous AI agent task workflow via the Agent Execution Coordinator."
      >
        <form onSubmit={handleCreateRun} className="flex flex-col gap-4 py-2">
          {createError && (
            <Alert variant="danger" title="DISPATCH ERROR">
              {createError}
            </Alert>
          )}

          <div>
            <label htmlFor="create-command" className="block text-xs font-mono text-text-secondary mb-1 uppercase tracking-wider">
              AGENT WORKFLOW COMMAND
            </label>
            <Select
              id="create-command"
              options={COMMAND_OPTIONS}
              value={createCommand}
              onChange={(e) => setCreateCommand(e.target.value)}
            />
          </div>

          <div>
            <label htmlFor="create-target-path" className="block text-xs font-mono text-text-secondary mb-1 uppercase tracking-wider">
              TARGET PATH / REPOSITORY SCOPE
            </label>
            <Input
              id="create-target-path"
              placeholder="e.g. apps/backend or leave blank for root"
              value={createTargetPath}
              onChange={(e) => setCreateTargetPath(e.target.value)}
            />
          </div>

          <div>
            <label htmlFor="create-task-desc" className="block text-xs font-mono text-text-secondary mb-1 uppercase tracking-wider">
              TASK INSTRUCTION / OBJECTIVE
            </label>
            <Textarea
              id="create-task-desc"
              rows={3}
              placeholder="Describe the task objective or leave blank for default inspection..."
              value={createTaskDescription}
              onChange={(e) => setCreateTaskDescription(e.target.value)}
            />
          </div>

          <div className="flex items-center gap-2 p-3 bg-surface-elevated border border-border rounded">
            <input
              type="checkbox"
              id="auto-dispatch"
              checked={createAutoDispatch}
              onChange={(e) => setCreateAutoDispatch(e.target.checked)}
              className="rounded bg-bg-secondary border-border text-accent-primary focus:ring-accent-primary"
            />
            <label htmlFor="auto-dispatch" className="text-xs font-mono text-text-primary cursor-pointer select-none">
              Dispatch immediately to execution coordinator
            </label>
          </div>

          <div className="flex items-center justify-end gap-3 pt-3 border-t border-border">
            <Button variant="outline" size="sm" type="button" onClick={() => setIsCreateOpen(false)}>
              Cancel
            </Button>
            <Button variant="cyan" size="sm" type="submit" isLoading={createLoading}>
              Dispatch Run
            </Button>
          </div>
        </form>
      </Modal>

      {/* Cancellation Confirmation Dialog */}
      <ConfirmDialog
        isOpen={Boolean(runToCancel)}
        onClose={() => setRunToCancel(null)}
        onConfirm={handleConfirmCancel}
        title="CANCEL AGENT RUN"
        description={`Are you sure you want to request cancellation for run ${runToCancel?.id ? runToCancel.id.slice(0, 8) : ''}? The workflow will safely stop at the next state checkpoint.`}
        confirmText="Yes, Cancel Run"
        variant="danger"
        isLoading={cancelLoading}
      />
    </div>
  );
}

export default RunsPage;
