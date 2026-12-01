import React, { useState, useEffect, useRef, useMemo } from 'react';
import Badge from '@/components/ui/Badge';
import Button from '@/components/ui/Button';
import { runsApi } from '@/services/runsApi';
import {
  CheckCircle2,
  XCircle,
  AlertCircle,
  RefreshCw,
  Terminal,
  Activity,
  Cpu,
  Clock,
  Radio,
  Search,
  Filter,
  Copy,
  Check,
  ChevronDown,
  ChevronRight,
  Flame,
  ArrowRight,
} from 'lucide-react';

export const INSPECT_STAGES = [
  { id: 'discovery', label: 'Discovery', node: 'discover_repository' },
  { id: 'context_collection', label: 'Context', node: 'collect_context' },
  { id: 'technology_detection', label: 'Tech Stack', node: 'detect_technologies' },
  { id: 'analysis_planning', label: 'Planning', node: 'plan_analysis' },
  { id: 'structure_analysis', label: 'Structure', node: 'analyze_structure' },
  { id: 'architecture_analysis', label: 'Architecture', node: 'analyze_architecture' },
  { id: 'dependency_analysis', label: 'Dependencies', node: 'analyze_dependencies' },
  { id: 'data_flow_analysis', label: 'Data Flow', node: 'analyze_data_flow' },
  { id: 'evidence_verification', label: 'Evidence', node: 'verify_evidence' },
  { id: 'quality_assessment', label: 'Quality', node: 'assess_quality' },
  { id: 'report_generation', label: 'Report Gen', node: 'generate_report' },
  { id: 'report_validation', label: 'Validation', node: 'validate_report' },
];

export function RunObservabilityPanel({ run, onRunUpdate }) {
  const [events, setEvents] = useState([]);
  const [telemetry, setTelemetry] = useState(null);
  const [streamStatus, setStreamStatus] = useState('idle'); // 'idle' | 'connecting' | 'live' | 'closed' | 'error' | 'replay'
  const [streamError, setStreamError] = useState(null);
  const [filterSeverity, setFilterSeverity] = useState('ALL');
  const [searchQuery, setSearchQuery] = useState('');
  const [autoScroll, setAutoScroll] = useState(true);
  const [expandedEvents, setExpandedEvents] = useState({});
  const [copied, setCopied] = useState(false);
  const [elapsedDuration, setElapsedDuration] = useState(0);

  const logContainerRef = useRef(null);
  const streamRef = useRef(null);
  const pollIntervalRef = useRef(null);

  const isTerminal = useMemo(() => {
    return ['completed', 'failed', 'cancelled'].includes(run?.status);
  }, [run?.status]);

  // Initial data loading (telemetry + historical events)
  useEffect(() => {
    if (!run?.id) return;

    let mounted = true;

    async function loadInitialData() {
      try {
        const [telData, eventsData] = await Promise.allSettled([
          runsApi.getRunTelemetry(run.id),
          runsApi.getRunEvents(run.id, { limit: 200 }),
        ]);

        if (!mounted) return;

        if (telData.status === 'fulfilled' && telData.value) {
          setTelemetry(telData.value);
        }
        if (eventsData.status === 'fulfilled' && eventsData.value?.events) {
          setEvents(eventsData.value.events);
        }
      } catch (err) {
        console.warn('Failed to load initial run telemetry or events:', err);
      }
    }

    loadInitialData();

    return () => {
      mounted = false;
    };
  }, [run?.id]);

  // Elapsed duration timer for running executions
  useEffect(() => {
    if (isTerminal || !run?.started_at) {
      if (run?.duration_seconds !== null && run?.duration_seconds !== undefined) {
        setElapsedDuration(run.duration_seconds);
      }
      return;
    }

    const startTime = new Date(run.started_at).getTime();
    const interval = setInterval(() => {
      const now = Date.now();
      setElapsedDuration(Math.max(0, Math.floor((now - startTime) / 1000)));
    }, 1000);

    return () => clearInterval(interval);
  }, [isTerminal, run?.started_at, run?.duration_seconds]);

  // Connect SSE Event Stream if run is active
  useEffect(() => {
    if (!run?.id) return;

    // If run is already completed/failed/cancelled, do not connect live SSE
    if (isTerminal) {
      setStreamStatus('replay');
      return;
    }

    let activeController = null;
    let cancelled = false;

    async function startStream() {
      setStreamStatus('connecting');
      setStreamError(null);

      try {
        activeController = await runsApi.connectRunEventStream(run.id, {
          onEvent: (eventObj, eventType) => {
            if (cancelled) return;

            setEvents((prev) => {
              // Avoid duplicate sequences
              if (prev.some((e) => e.sequence === eventObj.sequence)) {
                return prev;
              }
              const next = [...prev, eventObj];
              return next.sort((a, b) => a.sequence - b.sequence);
            });

            // Update live telemetry based on event
            setTelemetry((prevTel) => {
              const tel = prevTel ? { ...prevTel } : {
                total_tokens: 0,
                prompt_tokens: 0,
                completion_tokens: 0,
                models_used: [],
                warnings_count: 0,
                errors_count: 0,
                completed_nodes_count: 0,
                failed_nodes_count: 0,
              };

              if (eventType === 'llm.usage' || eventObj.data?.token_usage) {
                const u = eventObj.data?.token_usage || eventObj.data;
                tel.prompt_tokens = (tel.prompt_tokens || 0) + (u.prompt_tokens || 0);
                tel.completion_tokens = (tel.completion_tokens || 0) + (u.completion_tokens || 0);
                tel.total_tokens = tel.prompt_tokens + tel.completion_tokens;
              }

              if (eventObj.data?.model && !tel.models_used.includes(eventObj.data.model)) {
                tel.models_used = [...tel.models_used, eventObj.data.model];
              }

              if (eventObj.severity === 'WARNING' || eventType === 'execution.warning') {
                tel.warnings_count = (tel.warnings_count || 0) + 1;
              }
              if (eventObj.severity === 'ERROR' || eventType.endsWith('.failed')) {
                tel.errors_count = (tel.errors_count || 0) + 1;
              }

              if (eventType === 'workflow.node.completed') {
                tel.completed_nodes_count = (tel.completed_nodes_count || 0) + 1;
              }
              if (eventType === 'workflow.node.failed') {
                tel.failed_nodes_count = (tel.failed_nodes_count || 0) + 1;
              }

              return tel;
            });

            // Check if terminal event
            if (['run.completed', 'run.failed', 'run.cancelled'].includes(eventType)) {
              setStreamStatus('closed');
              if (onRunUpdate) onRunUpdate(eventObj);
            }
          },
          onError: (err) => {
            if (cancelled) return;
            console.warn('SSE Stream error:', err);
            setStreamStatus('error');
            setStreamError('Stream disconnected. Retrying...');
          },
          onClose: () => {
            if (cancelled) return;
            setStreamStatus('closed');
          },
        });

        if (!cancelled) {
          streamRef.current = activeController;
          setStreamStatus('live');
        } else if (activeController) {
          activeController.close();
        }
      } catch (err) {
        if (cancelled) return;
        console.warn('Failed to initialize stream ticket or SSE:', err);
        setStreamStatus('error');
        setStreamError(err?.message || 'Failed to open event stream');

        // Fallback polling every 3s
        pollIntervalRef.current = setInterval(async () => {
          try {
            const [t, ev] = await Promise.all([
              runsApi.getRunTelemetry(run.id),
              runsApi.getRunEvents(run.id, { limit: 200 }),
            ]);
            if (!cancelled) {
              if (t) setTelemetry(t);
              if (ev?.events) setEvents(ev.events);
            }
          } catch {
            // Ignore polling errors
          }
        }, 3000);
      }
    }

    startStream();

    return () => {
      cancelled = true;
      if (activeController) {
        activeController.close();
      }
      if (streamRef.current) {
        streamRef.current.close();
      }
      if (pollIntervalRef.current) {
        clearInterval(pollIntervalRef.current);
      }
    };
  }, [run?.id, isTerminal, onRunUpdate]);

  // Auto-scroll log box
  useEffect(() => {
    if (autoScroll && logContainerRef.current) {
      logContainerRef.current.scrollTop = logContainerRef.current.scrollHeight;
    }
  }, [events, autoScroll]);

  // Compute stage statuses
  const stageStates = useMemo(() => {
    const states = {};

    INSPECT_STAGES.forEach((stage) => {
      states[stage.id] = {
        status: 'pending', // 'pending' | 'running' | 'completed' | 'failed'
        duration_ms: null,
        message: null,
      };
    });

    events.forEach((evt) => {
      const stageKey = evt.stage;
      const nodeKey = evt.node;

      // Find matching stage
      let targetStageId = null;
      if (stageKey && states[stageKey]) {
        targetStageId = stageKey;
      } else if (nodeKey) {
        const found = INSPECT_STAGES.find((s) => s.node === nodeKey);
        if (found) targetStageId = found.id;
      }

      if (!targetStageId || !states[targetStageId]) return;

      if (evt.event_type.endsWith('.started')) {
        states[targetStageId].status = 'running';
      } else if (evt.event_type.endsWith('.completed')) {
        states[targetStageId].status = 'completed';
        if (evt.data?.duration_ms) {
          states[targetStageId].duration_ms = evt.data.duration_ms;
        }
      } else if (evt.event_type.endsWith('.failed')) {
        states[targetStageId].status = 'failed';
        if (evt.message) states[targetStageId].message = evt.message;
      }
    });

    // If the whole run completed successfully and all stages executed, mark any previous pending as completed
    if (run?.status === 'completed') {
      let lastCompletedIdx = -1;
      INSPECT_STAGES.forEach((s, idx) => {
        if (states[s.id].status === 'completed') {
          lastCompletedIdx = idx;
        }
      });
      // If report_validation completed or run is completed, mark all as completed
      if (lastCompletedIdx === INSPECT_STAGES.length - 1 || lastCompletedIdx > 0) {
        INSPECT_STAGES.forEach((s, idx) => {
          if (idx <= lastCompletedIdx && states[s.id].status !== 'failed') {
            states[s.id].status = 'completed';
          }
        });
      }
    }

    return states;
  }, [events, run?.status]);

  // Filter logs
  const filteredEvents = useMemo(() => {
    return events.filter((evt) => {
      if (filterSeverity !== 'ALL') {
        const sev = (evt.severity || 'INFO').toUpperCase();
        if (sev !== filterSeverity) return false;
      }
      if (searchQuery.trim()) {
        const query = searchQuery.toLowerCase();
        const msg = (evt.message || '').toLowerCase();
        const stage = (evt.stage || '').toLowerCase();
        const type = (evt.event_type || '').toLowerCase();
        return msg.includes(query) || stage.includes(query) || type.includes(query);
      }
      return true;
    });
  }, [events, filterSeverity, searchQuery]);

  const handleCopyLogs = () => {
    const logText = filteredEvents
      .map((e) => `[#${e.sequence}] [${e.created_at || ''}] [${e.severity || 'INFO'}] [${e.stage || e.node || 'workflow'}] ${e.message || e.event_type}`)
      .join('\n');
    navigator.clipboard.writeText(logText);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  const toggleExpand = (seq) => {
    setExpandedEvents((prev) => ({
      ...prev,
      [seq]: !prev[seq],
    }));
  };

  const totalTokens = telemetry?.total_tokens ?? 0;
  const promptTokens = telemetry?.prompt_tokens ?? 0;
  const completionTokens = telemetry?.completion_tokens ?? 0;
  const modelsUsed = telemetry?.models_used || [];
  const warningsCount = telemetry?.warnings_count ?? 0;
  const errorsCount = telemetry?.errors_count ?? 0;

  return (
    <div className="flex flex-col gap-4">
      {/* Stream Status & Telemetry Bar */}
      <div className="bg-bg-primary border border-border rounded p-3 flex flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border pb-2.5">
          <div className="flex items-center gap-2">
            <Activity className="w-4 h-4 text-accent-highlight" />
            <span className="text-xs font-mono font-bold tracking-wider text-text-primary uppercase">
              LIVE EXECUTION OBSERVABILITY
            </span>
          </div>

          <div className="flex items-center gap-2">
            {streamStatus === 'live' && (
              <Badge variant="success" size="sm" dot className="animate-pulse">
                LIVE STREAMING
              </Badge>
            )}
            {streamStatus === 'connecting' && (
              <Badge variant="cyan" size="sm" dot>
                CONNECTING...
              </Badge>
            )}
            {streamStatus === 'replay' && (
              <Badge variant="default" size="sm">
                REPLAY / PERSISTED
              </Badge>
            )}
            {streamStatus === 'closed' && (
              <Badge variant="outline" size="sm">
                STREAM CLOSED
              </Badge>
            )}
            {streamStatus === 'error' && (
              <Badge variant="danger" size="sm" dot>
                {streamError || 'STREAM ERROR'}
              </Badge>
            )}
          </div>
        </div>

        {/* Telemetry Metrics Grid */}
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-xs font-mono">
          <div className="p-2 bg-surface-elevated border border-border rounded flex flex-col gap-0.5">
            <span className="text-[10px] text-text-secondary uppercase">TOTAL TOKENS</span>
            <span className="text-sm font-bold text-accent-highlight">
              {totalTokens.toLocaleString()}
            </span>
            <span className="text-[10px] text-text-secondary">
              P: {promptTokens.toLocaleString()} / C: {completionTokens.toLocaleString()}
            </span>
          </div>

          <div className="p-2 bg-surface-elevated border border-border rounded flex flex-col gap-0.5">
            <span className="text-[10px] text-text-secondary uppercase">MODELS USED</span>
            <div className="flex flex-wrap gap-1 mt-0.5">
              {modelsUsed.length > 0 ? (
                modelsUsed.map((m, idx) => (
                  <Badge key={idx} variant="cyan" size="sm">
                    {m.split('/').pop()}
                  </Badge>
                ))
              ) : (
                <span className="text-text-secondary italic text-[11px]">Pending LLM</span>
              )}
            </div>
          </div>

          <div className="p-2 bg-surface-elevated border border-border rounded flex flex-col gap-0.5">
            <span className="text-[10px] text-text-secondary uppercase">EXECUTION DURATION</span>
            <span className="text-sm font-bold text-text-primary">
              {elapsedDuration > 0 ? `${elapsedDuration}s` : '0s'}
            </span>
            <span className="text-[10px] text-text-secondary">
              {isTerminal ? 'Finished' : 'Running clock'}
            </span>
          </div>

          <div className="p-2 bg-surface-elevated border border-border rounded flex flex-col gap-0.5">
            <span className="text-[10px] text-text-secondary uppercase">TELEMETRY ISSUES</span>
            <div className="flex items-center gap-2 mt-0.5">
              <span className={`font-bold ${warningsCount > 0 ? 'text-status-warning' : 'text-text-secondary'}`}>
                {warningsCount} Warn
              </span>
              <span className="text-text-secondary">/</span>
              <span className={`font-bold ${errorsCount > 0 ? 'text-status-danger' : 'text-text-secondary'}`}>
                {errorsCount} Err
              </span>
            </div>
            <span className="text-[10px] text-text-secondary">
              {events.length} events logged
            </span>
          </div>
        </div>
      </div>

      {/* 12-Stage Visual Stepper (for Inspect Workflow) */}
      {run?.command === 'inspect' && (
        <div className="bg-surface-elevated border border-border rounded p-3 flex flex-col gap-2.5">
          <div className="flex items-center justify-between border-b border-border pb-1.5">
            <span className="text-xs font-mono font-bold uppercase tracking-wider text-text-primary">
              WORKFLOW PIPELINE STAGES (12 STAGES)
            </span>
            <span className="text-[11px] font-mono text-text-secondary">
              {Object.values(stageStates).filter((s) => s.status === 'completed').length} / 12 COMPLETED
            </span>
          </div>

          <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 gap-2 pt-1">
            {INSPECT_STAGES.map((stage, idx) => {
              const state = stageStates[stage.id] || { status: 'pending' };
              const isRunning = state.status === 'running';
              const isCompleted = state.status === 'completed';
              const isFailed = state.status === 'failed';

              return (
                <div
                  key={stage.id}
                  className={`p-2 rounded border transition-all text-xs font-mono flex flex-col gap-1 ${
                    isRunning
                      ? 'bg-accent-primary/10 border-accent-primary animate-pulse'
                      : isCompleted
                      ? 'bg-status-success/5 border-status-success/40'
                      : isFailed
                      ? 'bg-status-danger/10 border-status-danger'
                      : 'bg-bg-secondary/60 border-border text-text-secondary'
                  }`}
                >
                  <div className="flex items-center justify-between">
                    <span className="text-[10px] text-text-secondary">
                      {String(idx + 1).padStart(2, '0')}
                    </span>
                    {isCompleted && (
                      <CheckCircle2 className="w-3.5 h-3.5 text-status-success shrink-0" />
                    )}
                    {isRunning && (
                      <RefreshCw className="w-3.5 h-3.5 text-accent-highlight animate-spin shrink-0" />
                    )}
                    {isFailed && (
                      <XCircle className="w-3.5 h-3.5 text-status-danger shrink-0" />
                    )}
                    {!isCompleted && !isRunning && !isFailed && (
                      <span className="w-2 h-2 rounded-full bg-border shrink-0" />
                    )}
                  </div>
                  <div className="font-semibold text-text-primary truncate" title={stage.label}>
                    {stage.label}
                  </div>
                  <div className="text-[10px] text-text-secondary truncate">
                    {state.duration_ms ? `${(state.duration_ms / 1000).toFixed(1)}s` : isRunning ? 'active' : state.status}
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* Structured Real-Time Event Log Viewer */}
      <div className="bg-bg-primary border border-border rounded flex flex-col overflow-hidden">
        {/* Log Viewer Controls Header */}
        <div className="p-2.5 bg-surface-elevated border-b border-border flex flex-wrap items-center justify-between gap-2 text-xs font-mono">
          <div className="flex items-center gap-2">
            <Terminal className="w-3.5 h-3.5 text-accent-secondary" />
            <span className="font-bold text-text-primary uppercase tracking-wider">
              REAL-TIME EVENT LOGS
            </span>
            <Badge variant="cyan" size="sm">
              {filteredEvents.length}
            </Badge>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {/* Search Input */}
            <div className="relative">
              <input
                type="text"
                placeholder="Search logs..."
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                className="bg-bg-primary border border-border text-text-primary text-[11px] font-mono px-2 py-1 pl-6 rounded focus:outline-none focus:border-accent-primary w-28 sm:w-36"
              />
              <Search className="w-3 h-3 text-text-secondary absolute left-1.5 top-2" />
            </div>

            {/* Severity Filter */}
            <div className="flex items-center border border-border rounded overflow-hidden">
              {['ALL', 'INFO', 'WARN', 'ERROR'].map((sev) => (
                <button
                  key={sev}
                  type="button"
                  onClick={() => setFilterSeverity(sev)}
                  className={`px-1.5 py-0.5 text-[10px] font-mono uppercase transition-colors ${
                    filterSeverity === sev
                      ? 'bg-accent-primary text-white font-bold'
                      : 'bg-surface-elevated text-text-secondary hover:text-text-primary'
                  }`}
                >
                  {sev}
                </button>
              ))}
            </div>

            {/* Auto-scroll Toggle */}
            <button
              type="button"
              onClick={() => setAutoScroll(!autoScroll)}
              className={`px-2 py-1 text-[10px] font-mono uppercase rounded border transition-colors ${
                autoScroll
                  ? 'border-accent-secondary text-accent-secondary bg-accent-secondary/10'
                  : 'border-border text-text-secondary hover:text-text-primary'
              }`}
              title="Toggle automatic scrolling on incoming events"
            >
              Scroll: {autoScroll ? 'ON' : 'OFF'}
            </button>

            {/* Copy Logs Button */}
            <Button
              variant="outline"
              size="sm"
              onClick={handleCopyLogs}
              title="Copy filtered logs to clipboard"
              leftIcon={copied ? <Check className="w-3 h-3 text-status-success" /> : <Copy className="w-3 h-3" />}
            >
              {copied ? 'Copied' : 'Copy'}
            </Button>
          </div>
        </div>

        {/* Scrollable Monospace Logs Area */}
        <div
          ref={logContainerRef}
          className="p-3 bg-bg-primary overflow-y-auto max-h-72 min-h-48 font-mono text-xs flex flex-col gap-1 divide-y divide-border/30"
        >
          {filteredEvents.length === 0 ? (
            <div className="py-8 text-center text-text-secondary italic">
              {events.length === 0 ? 'Awaiting execution events...' : 'No events match the search filter.'}
            </div>
          ) : (
            filteredEvents.map((evt) => {
              const seqStr = String(evt.sequence ?? 0).padStart(3, '0');
              const sev = (evt.severity || 'INFO').toUpperCase();
              const timeStr = evt.created_at ? new Date(evt.created_at).toLocaleTimeString() : '';
              const isExpanded = Boolean(expandedEvents[evt.sequence]);
              const hasData = evt.data && Object.keys(evt.data).length > 0;

              let sevBadgeVariant = 'cyan';
              if (sev === 'WARN' || sev === 'WARNING') sevBadgeVariant = 'warning';
              if (sev === 'ERROR' || sev === 'CRITICAL') sevBadgeVariant = 'danger';

              return (
                <div key={evt.id || evt.sequence} className="pt-1 pb-1 flex flex-col gap-1">
                  <div className="flex items-start gap-2 leading-relaxed">
                    <span className="text-text-secondary select-none text-[10px] shrink-0 pt-0.5">
                      #{seqStr}
                    </span>
                    {timeStr && (
                      <span className="text-text-secondary select-none text-[10px] shrink-0 pt-0.5">
                        {timeStr}
                      </span>
                    )}
                    <Badge variant={sevBadgeVariant} size="sm" className="shrink-0">
                      {sev}
                    </Badge>
                    {(evt.stage || evt.node) && (
                      <span className="text-accent-secondary text-[11px] font-semibold shrink-0">
                        [{evt.stage || evt.node}]
                      </span>
                    )}
                    <span className="text-text-primary flex-1 break-words">
                      {evt.message || evt.event_type}
                    </span>
                    {hasData && (
                      <button
                        type="button"
                        onClick={() => toggleExpand(evt.sequence)}
                        className="text-text-secondary hover:text-accent-highlight p-0.5"
                        title="View event payload details"
                      >
                        {isExpanded ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
                      </button>
                    )}
                  </div>

                  {/* Expanded Payload Data */}
                  {isExpanded && hasData && (
                    <div className="ml-8 p-2 bg-surface-elevated border border-border rounded text-[11px] overflow-x-auto text-accent-highlight">
                      <pre className="whitespace-pre-wrap">{JSON.stringify(evt.data, null, 2)}</pre>
                    </div>
                  )}
                </div>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
}

export default RunObservabilityPanel;
