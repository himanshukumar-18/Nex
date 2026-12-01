import React, { useState } from 'react';
import Badge from '@/components/ui/Badge';
import Button from '@/components/ui/Button';
import { Table, TableHeader, TableBody, TableRow, TableHead, TableCell } from '@/components/ui/Table';
import {
  CheckCircle2,
  AlertTriangle,
  AlertCircle,
  Info,
  ChevronDown,
  ChevronRight,
  Code2,
  Layers,
  Component,
  Lightbulb,
  TrendingUp,
  Shield,
  Download,
  Copy,
  Check,
  ExternalLink,
  FileText,
} from 'lucide-react';

const SEVERITY_VARIANT = {
  critical: 'red',
  high: 'red',
  medium: 'yellow',
  low: 'cyan',
  info: 'default',
};

const SEVERITY_ICON = {
  critical: AlertCircle,
  high: AlertTriangle,
  medium: AlertTriangle,
  low: Info,
  info: Info,
};

function SectionHeader({ icon: Icon, label, action }) {
  return (
    <div className="flex items-center justify-between pb-2 border-b border-border">
      <div className="flex items-center gap-2">
        {Icon && <Icon size={14} className="text-accent-primary flex-shrink-0" />}
        <span className="text-xs font-mono font-bold uppercase tracking-wider text-text-secondary">
          {label}
        </span>
      </div>
      {action}
    </div>
  );
}

function ScoreBar({ score, label }) {
  const pct = Math.max(0, Math.min(100, score ?? 0));
  const color =
    pct >= 80
      ? 'bg-status-success'
      : pct >= 60
      ? 'bg-status-warning'
      : 'bg-status-danger';
  return (
    <div className="flex items-center gap-3">
      <span className="text-xs font-mono text-text-secondary w-40 flex-shrink-0">{label}</span>
      <div className="flex-1 h-1.5 bg-surface-elevated rounded-full overflow-hidden border border-border">
        <div className={`h-full rounded-full ${color}`} style={{ width: `${pct}%` }} />
      </div>
      <span className="text-xs font-mono font-bold text-text-primary w-12 text-right">
        {pct}/100
      </span>
    </div>
  );
}

function EvidenceItem({ evidence, repository, commitSha }) {
  const [copied, setCopied] = useState(false);
  const path = typeof evidence === 'object' ? evidence.path : String(evidence);
  const lineStart = typeof evidence === 'object' ? evidence.line_start : null;
  const lineEnd = typeof evidence === 'object' ? evidence.line_end : null;
  const snippet = typeof evidence === 'object' ? evidence.snippet : '';
  const explanation = typeof evidence === 'object' ? evidence.explanation : '';

  const hasGithubLink = Boolean(repository?.html_url && commitSha && path);
  let githubUrl = '';
  if (hasGithubLink) {
    const cleanBase = repository.html_url.replace(/\/$/, '');
    githubUrl = `${cleanBase}/blob/${commitSha}/${path}`;
    if (lineStart != null) {
      githubUrl += `#L${lineStart}${lineEnd != null && lineEnd !== lineStart ? `-L${lineEnd}` : ''}`;
    }
  }

  const lineRangeStr =
    lineStart != null
      ? `:${lineStart}${lineEnd != null && lineEnd !== lineStart ? `-${lineEnd}` : ''}`
      : '';

  const handleCopy = () => {
    if (navigator?.clipboard?.writeText) {
      navigator.clipboard.writeText(`${path}${lineRangeStr}`);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    }
  };

  return (
    <div className="flex flex-col gap-1.5 p-2.5 bg-bg-primary border border-border rounded text-xs font-mono">
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <div className="flex items-center gap-1.5 min-w-0">
          <FileText size={12} className="text-accent-secondary shrink-0" />
          {hasGithubLink ? (
            <a
              href={githubUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="text-accent-highlight hover:underline flex items-center gap-1 truncate"
              title="Open verified commit file in GitHub"
            >
              <span className="truncate">{path}{lineRangeStr}</span>
              <ExternalLink size={10} className="shrink-0" />
            </a>
          ) : (
            <span className="text-text-primary font-semibold truncate">{path}{lineRangeStr}</span>
          )}
        </div>
        <button
          type="button"
          onClick={handleCopy}
          className="text-text-secondary hover:text-text-primary transition-colors flex items-center gap-1 text-[11px] shrink-0"
          title="Copy file path"
        >
          {copied ? <Check size={11} className="text-status-success" /> : <Copy size={11} />}
          <span>{copied ? 'Copied' : 'Copy'}</span>
        </button>
      </div>

      {explanation && (
        <p className="text-text-secondary font-sans text-xs leading-relaxed">{explanation}</p>
      )}

      {snippet && (
        <pre className="bg-bg-secondary p-2 rounded border border-border text-[11px] font-mono text-text-primary overflow-x-auto whitespace-pre-wrap max-h-48">
          <code>{snippet}</code>
        </pre>
      )}
    </div>
  );
}

/**
 * InspectionReportViewer
 *
 * Renders a structured InspectionReport (run.result) with sections for:
 * summary, technologies, components, findings with evidence, assessment,
 * recommendations, confidence/limitations, and export utilities.
 *
 * Props:
 *   report {Object|null} — the InspectionReport payload from run.result
 *   repository {Object|null} — optional connected GitHub repository info
 *   commitSha {string|null} — optional commit SHA for verified GitHub links
 *   runId {string|null} — run identifier for export filenames
 */
export function InspectionReportViewer({ report, repository = null, commitSha = null, runId = null }) {
  const [rawOpen, setRawOpen] = useState(false);
  const [copiedReport, setCopiedReport] = useState(false);
  const [expandedFindings, setExpandedFindings] = useState({});

  if (!report || typeof report !== 'object') {
    return (
      <div className="p-6 border border-dashed border-border rounded text-center bg-bg-secondary" data-testid="inspection-report-pending">
        <p className="text-xs font-mono text-text-secondary italic">
          REPORT PENDING — Inspection result will appear here once workflow execution completes.
        </p>
      </div>
    );
  }

  const {
    summary,
    architecture_type,
    architecture_description,
    technologies = [],
    key_components = [],
    findings = [],
    assessment = {},
    entry_points = [],
    integrations = [],
    confidence,
    limitations,
    schema_version,
  } = report;

  const {
    maintainability_score,
    readiness_for_automation,
    strengths = [],
    risks = [],
    next_recommended_actions = [],
  } = assessment;

  const handleDownloadJson = () => {
    const jsonStr = JSON.stringify(report, null, 2);
    const blob = new Blob([jsonStr], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `inspection-report-${runId ? runId.slice(0, 8) : 'report'}.json`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const handleCopyJson = () => {
    if (navigator?.clipboard?.writeText) {
      navigator.clipboard.writeText(JSON.stringify(report, null, 2));
      setCopiedReport(true);
      setTimeout(() => setCopiedReport(false), 2000);
    }
  };

  const toggleFinding = (id) => {
    setExpandedFindings((prev) => ({
      ...prev,
      [id]: !prev[id],
    }));
  };

  return (
    <div className="flex flex-col gap-6" data-testid="inspection-report-viewer">
      {/* ── Actions Bar (Export & Raw Toggle) ── */}
      <div className="flex items-center justify-between gap-3 p-3 bg-surface-elevated border border-border rounded flex-wrap">
        <div className="flex items-center gap-2">
          <Badge variant="cyan" size="sm">
            SCHEMA V{schema_version || '1.0.0'}
          </Badge>
          {architecture_type && (
            <Badge variant="default" size="sm">
              {architecture_type.toUpperCase().replace(/_/g, ' ')}
            </Badge>
          )}
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant="ghost"
            size="sm"
            onClick={handleCopyJson}
            leftIcon={copiedReport ? <Check size={12} className="text-status-success" /> : <Copy size={12} />}
          >
            {copiedReport ? 'Copied' : 'Copy JSON'}
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={handleDownloadJson}
            leftIcon={<Download size={12} />}
          >
            Download Report
          </Button>
        </div>
      </div>

      {/* ── Summary ── */}
      {(summary || architecture_description) && (
        <div className="flex flex-col gap-3">
          <SectionHeader icon={Layers} label="Executive Summary" />
          {summary && (
            <p className="text-sm font-sans text-text-primary leading-relaxed">{summary}</p>
          )}
          {architecture_description && (
            <p className="text-xs font-mono text-text-secondary leading-relaxed bg-surface-elevated p-3 rounded border border-border">
              {architecture_description}
            </p>
          )}
        </div>
      )}

      {/* ── Engineering Assessment ── */}
      {(maintainability_score !== undefined || readiness_for_automation !== undefined) && (
        <div className="flex flex-col gap-3">
          <SectionHeader icon={TrendingUp} label="Engineering Assessment" />
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4 p-4 bg-surface-elevated border border-border rounded">
            {maintainability_score !== undefined && (
              <ScoreBar score={maintainability_score} label="Maintainability" />
            )}
            {readiness_for_automation !== undefined && (
              <ScoreBar score={readiness_for_automation} label="Automation Readiness" />
            )}
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4 mt-1">
            {strengths.length > 0 && (
              <div className="flex flex-col gap-2 p-3 bg-surface-elevated border border-border rounded">
                <span className="text-xs font-mono font-bold text-status-success uppercase tracking-wider flex items-center gap-1.5">
                  <CheckCircle2 size={13} />
                  Strengths ({strengths.length})
                </span>
                <ul className="flex flex-col gap-1.5">
                  {strengths.map((s, i) => (
                    <li key={i} className="flex items-start gap-2 text-xs font-sans text-text-primary leading-relaxed">
                      <span className="text-status-success shrink-0 mt-0.5">•</span>
                      <span>{s}</span>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {risks.length > 0 && (
              <div className="flex flex-col gap-2 p-3 bg-surface-elevated border border-border rounded">
                <span className="text-xs font-mono font-bold text-status-warning uppercase tracking-wider flex items-center gap-1.5">
                  <AlertTriangle size={13} />
                  Identified Risks ({risks.length})
                </span>
                <ul className="flex flex-col gap-1.5">
                  {risks.map((r, i) => (
                    <li key={i} className="flex items-start gap-2 text-xs font-sans text-text-primary leading-relaxed">
                      <span className="text-status-warning shrink-0 mt-0.5">•</span>
                      <span>{r}</span>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        </div>
      )}

      {/* ── Technologies ── */}
      {technologies.length > 0 && (
        <div className="flex flex-col gap-3">
          <SectionHeader icon={Code2} label={`Detected Technologies (${technologies.length})`} />
          <div className="overflow-x-auto border border-border rounded">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Technology</TableHead>
                  <TableHead>Category</TableHead>
                  <TableHead>Version</TableHead>
                  <TableHead>Confidence</TableHead>
                  <TableHead>Source</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {technologies.map((t, i) => (
                  <TableRow key={i}>
                    <TableCell className="font-mono font-semibold text-text-primary">{t.name || '—'}</TableCell>
                    <TableCell className="capitalize text-text-secondary">{t.category || '—'}</TableCell>
                    <TableCell className="font-mono text-text-primary">{t.version || '—'}</TableCell>
                    <TableCell className="font-mono text-text-secondary">
                      {t.confidence !== undefined ? `${Math.round(t.confidence * 100)}%` : '—'}
                    </TableCell>
                    <TableCell className="text-text-secondary font-mono text-xs">{t.source || '—'}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        </div>
      )}

      {/* ── Key Components ── */}
      {key_components.length > 0 && (
        <div className="flex flex-col gap-3">
          <SectionHeader icon={Component} label={`Key Architectural Components (${key_components.length})`} />
          <div className="overflow-x-auto border border-border rounded">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Component</TableHead>
                  <TableHead>Files</TableHead>
                  <TableHead>Description</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {key_components.map((c, i) => (
                  <TableRow key={i}>
                    <TableCell className="font-mono font-semibold text-text-primary">{c.name || '—'}</TableCell>
                    <TableCell className="font-mono text-text-secondary">{c.file_count ?? '—'}</TableCell>
                    <TableCell className="text-text-secondary leading-relaxed">{c.description || '—'}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        </div>
      )}

      {/* ── Findings & Evidence ── */}
      {findings.length > 0 && (
        <div className="flex flex-col gap-3">
          <SectionHeader icon={Shield} label={`Evidence-Based Findings (${findings.length})`} />
          <div className="flex flex-col gap-3">
            {findings.map((f, i) => {
              const findingId = f.id || `F-${i + 1}`;
              const isExpanded = expandedFindings[findingId] ?? true;
              const SevIcon = SEVERITY_ICON[f.severity] || Info;
              const evidenceList = Array.isArray(f.evidence) ? f.evidence : [];

              return (
                <div
                  key={findingId}
                  className="bg-surface-elevated border border-border rounded overflow-hidden flex flex-col"
                  data-testid={`finding-card-${findingId}`}
                >
                  {/* Finding Header */}
                  <div
                    className="p-3.5 flex items-center justify-between gap-3 cursor-pointer hover:bg-bg-secondary/50 transition-colors select-none"
                    onClick={() => toggleFinding(findingId)}
                  >
                    <div className="flex items-center gap-2.5 flex-wrap flex-1 min-w-0">
                      <SevIcon size={14} className={f.severity === 'critical' || f.severity === 'high' ? 'text-status-danger' : 'text-status-warning'} />
                      <span className="font-mono text-xs font-bold text-text-primary">{findingId}</span>
                      <Badge variant={SEVERITY_VARIANT[f.severity] || 'default'} size="sm">
                        {(f.severity || 'info').toUpperCase()}
                      </Badge>
                      {f.category && (
                        <Badge variant="default" size="sm">
                          {f.category.toUpperCase()}
                        </Badge>
                      )}
                      <span className="text-xs font-sans font-semibold text-text-primary truncate">
                        {f.title || 'Untitled Finding'}
                      </span>
                    </div>
                    <div className="flex items-center gap-2 shrink-0">
                      {evidenceList.length > 0 && (
                        <span className="text-[11px] font-mono text-text-secondary">
                          {evidenceList.length} evidence
                        </span>
                      )}
                      {isExpanded ? <ChevronDown size={14} className="text-text-secondary" /> : <ChevronRight size={14} />}
                    </div>
                  </div>

                  {/* Finding Body */}
                  {isExpanded && (
                    <div className="p-4 pt-1 border-t border-border/60 flex flex-col gap-3 bg-bg-secondary/20">
                      {f.description && (
                        <p className="text-xs font-sans text-text-primary leading-relaxed">
                          {f.description}
                        </p>
                      )}

                      {/* Evidence References */}
                      {evidenceList.length > 0 && (
                        <div className="flex flex-col gap-2 mt-1">
                          <span className="text-[11px] font-mono uppercase tracking-wider text-text-secondary font-bold">
                            Supporting Evidence & Source References
                          </span>
                          <div className="flex flex-col gap-2">
                            {evidenceList.map((ev, evIdx) => (
                              <EvidenceItem
                                key={evIdx}
                                evidence={ev}
                                repository={repository}
                                commitSha={commitSha}
                              />
                            ))}
                          </div>
                        </div>
                      )}

                      {/* Recommendation */}
                      {f.recommendation && (
                        <div className="flex items-start gap-2 p-2.5 bg-accent-primary/10 border border-accent-primary/30 rounded text-xs font-sans mt-1">
                          <Lightbulb size={13} className="text-accent-primary shrink-0 mt-0.5" />
                          <div className="flex flex-col gap-0.5">
                            <span className="font-mono font-bold text-accent-highlight text-[11px] uppercase tracking-wider">
                              Recommendation
                            </span>
                            <span className="text-text-primary leading-relaxed">{f.recommendation}</span>
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* ── Recommended Next Steps ── */}
      {next_recommended_actions.length > 0 && (
        <div className="flex flex-col gap-3">
          <SectionHeader icon={Lightbulb} label="Recommended Next Steps" />
          <div className="p-4 bg-surface-elevated border border-border rounded">
            <ol className="flex flex-col gap-2 list-none">
              {next_recommended_actions.map((action, i) => (
                <li key={i} className="flex items-start gap-2.5 text-xs font-sans text-text-primary">
                  <span className="font-mono text-accent-primary flex-shrink-0 font-bold">
                    {String(i + 1).padStart(2, '0')}.
                  </span>
                  <span className="leading-relaxed">{action}</span>
                </li>
              ))}
            </ol>
          </div>
        </div>
      )}

      {/* ── Entry Points & Integrations ── */}
      {(entry_points.length > 0 || integrations.length > 0) && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {entry_points.length > 0 && (
            <div className="p-3 bg-surface-elevated border border-border rounded flex flex-col gap-2 text-xs font-mono">
              <span className="text-text-secondary font-bold uppercase tracking-wider">Entry Points</span>
              <div className="flex flex-wrap gap-1.5">
                {entry_points.map((ep, i) => (
                  <Badge key={i} variant="default" size="sm">{ep}</Badge>
                ))}
              </div>
            </div>
          )}
          {integrations.length > 0 && (
            <div className="p-3 bg-surface-elevated border border-border rounded flex flex-col gap-2 text-xs font-mono">
              <span className="text-text-secondary font-bold uppercase tracking-wider">Integrations</span>
              <div className="flex flex-wrap gap-1.5">
                {integrations.map((ig, i) => (
                  <Badge key={i} variant="cyan" size="sm">{ig}</Badge>
                ))}
              </div>
            </div>
          )}
        </div>
      )}

      {/* ── Confidence & Limitations ── */}
      {(confidence !== undefined || limitations) && (
        <div className="p-3 bg-surface-elevated border border-border rounded flex flex-col gap-1.5 text-xs font-mono">
          {confidence !== undefined && (
            <div className="flex items-center gap-2">
              <span className="text-text-secondary uppercase">Confidence Assessment:</span>
              <Badge variant="cyan" size="sm">
                {String(confidence).toUpperCase()}
              </Badge>
            </div>
          )}
          {limitations && (
            <p className="text-text-secondary font-sans text-xs leading-relaxed">
              <span className="font-mono font-bold text-text-primary uppercase mr-1">Limitations:</span>
              {limitations}
            </p>
          )}
        </div>
      )}

      {/* ── Collapsible Raw JSON Viewer ── */}
      <div className="flex flex-col gap-2 border-t border-border pt-4">
        <button
          type="button"
          onClick={() => setRawOpen((v) => !v)}
          className="flex items-center gap-1.5 text-xs font-mono text-text-secondary hover:text-text-primary transition-colors w-fit"
          aria-expanded={rawOpen}
          data-testid="raw-json-toggle"
        >
          {rawOpen ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
          {rawOpen ? 'HIDE RAW JSON' : 'VIEW RAW JSON'}
        </button>
        {rawOpen && (
          <pre
            className="text-xs font-mono text-accent-highlight bg-bg-secondary border border-border rounded p-3 overflow-x-auto whitespace-pre-wrap max-h-96"
            data-testid="raw-json-content"
          >
            {JSON.stringify(report, null, 2)}
          </pre>
        )}
      </div>
    </div>
  );
}

export default InspectionReportViewer;
