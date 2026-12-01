import React, { useState, useEffect, useCallback, useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import PageHeader from '@/layouts/PageHeader';
import Breadcrumb from '@/layouts/Breadcrumb';
import Badge from '@/components/ui/Badge';
import Button from '@/components/ui/Button';
import Input from '@/components/ui/Input';
import { Modal } from '@/components/ui/Modal';
import {
  Table,
  TableHeader,
  TableBody,
  TableRow,
  TableHead,
  TableCell,
} from '@/components/ui/Table';
import EmptyState from '@/components/feedback/EmptyState';
import LoadingSpinner from '@/components/feedback/LoadingSpinner';
import { repositoryApi, githubApi } from '@/services';
import {
  FolderGit2,
  RefreshCw,
  Search,
  ExternalLink,
  Lock,
  Unlock,
  GitFork,
  Archive,
  GitBranch,
  Copy,
  Check,
  AlertCircle,
  Database,
  ShieldCheck,
  SlidersHorizontal,
  GitPullRequest,
  Plus,
  ArrowRight,
  GitCommit,
  Brain,
  Layers,
  Network,
  Activity,
  FileCode,
  Play,
  AlertTriangle,
} from 'lucide-react';

/**
 * Normalize backend RepositoryIntelligenceOverview payloads and legacy UI test shapes
 * into a unified view-model without losing backwards compatibility.
 */
function normalizeIntelligenceOverview(raw) {
  if (!raw) return null;
  const rawStatus = String(raw.status || raw.index_status || 'not_indexed').toLowerCase();
  const normalizedStatus = rawStatus === 'ready' || rawStatus === 'completed' ? 'completed' : rawStatus;
  const displayStatus = raw.index_status
    ? String(raw.index_status).toUpperCase()
    : rawStatus.toUpperCase();

  const disc = raw.discovery_summary || {};
  let languagesMap = raw.structure?.languages ?? disc.languages ?? {};
  if (Array.isArray(languagesMap)) {
    languagesMap = Object.fromEntries(languagesMap.map((lang) => [String(lang), null]));
  }

  const structure = raw.structure || {
    languages: languagesMap,
    frameworks: disc.frameworks || [],
    entry_points: disc.entry_points || [],
  };

  let archObj = raw.architecture;
  if (!archObj) {
    if (Array.isArray(raw.architecture_layers)) {
      archObj = Object.fromEntries(
        raw.architecture_layers.map((layer) => [
          layer.layer_name || layer.title || 'layer',
          { file_count: (layer.evidence_files || []).length || layer.file_count || 0 },
        ])
      );
    } else {
      archObj = {};
    }
  }

  const stats = raw.stats || {
    total_files: raw.total_files || 0,
    total_symbols: raw.total_symbols || 0,
    total_dependencies: raw.total_dependencies || 0,
    total_chunks: raw.total_chunks || 0,
    embedded_chunks: raw.embedded_chunks ?? raw.total_chunks ?? 0,
  };

  return {
    ...raw,
    status: normalizedStatus,
    displayStatus,
    stats,
    structure: {
      ...structure,
      languages: languagesMap,
    },
    architecture: archObj,
  };
}

export function ProjectsPage() {
  const navigate = useNavigate();

  // State
  const [repositories, setRepositories] = useState([]);
  const [loading, setLoading] = useState(true);
  const [syncing, setSyncing] = useState(false);
  const [error, setError] = useState(null);
  const [notification, setNotification] = useState(null);
  const [githubStatus, setGitHubStatus] = useState(null);
  const [syncMetrics, setSyncMetrics] = useState(null);

  // Filters
  const [searchQuery, setSearchQuery] = useState('');
  const [visibilityFilter, setVisibilityFilter] = useState('all'); // 'all' | 'public' | 'private'
  const [languageFilter, setLanguageFilter] = useState('all');

  // Detail Modal & Tabs
  const [selectedRepo, setSelectedRepo] = useState(null);
  const [modalTab, setModalTab] = useState('overview'); // 'overview' | 'operations' | 'pulls'
  const [copiedField, setCopiedField] = useState(null);
  const [repoOperations, setRepoOperations] = useState([]);
  const [operationsLoading, setOperationsLoading] = useState(false);

  // Pull Requests State
  const [pullRequests, setPullRequests] = useState([]);
  const [pullsLoading, setPullsLoading] = useState(false);
  const [syncingPrNumber, setSyncingPrNumber] = useState(null);
  const [showCreatePr, setShowCreatePr] = useState(false);

  // PR Form State
  const [newPrTitle, setNewPrTitle] = useState('');
  const [newPrBody, setNewPrBody] = useState('');
  const [newPrHead, setNewPrHead] = useState('');
  const [newPrBase, setNewPrBase] = useState('');
  const [newPrDraft, setNewPrDraft] = useState(false);
  const [prPreview, setPrPreview] = useState(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [creatingPr, setCreatingPr] = useState(false);
  const [prError, setPrError] = useState(null);

  // Repository Intelligence State
  const [repoIntelligence, setRepoIntelligence] = useState(null);
  const [intelLoading, setIntelLoading] = useState(false);
  const [intelIndexing, setIntelIndexing] = useState(false);
  const [intelSearchQuery, setIntelSearchQuery] = useState('');
  const [intelSymbolType, setIntelSymbolType] = useState('all');
  const [intelSearchMode, setIntelSearchMode] = useState('hybrid');
  const [intelSearchResults, setIntelSearchResults] = useState(null);
  const [intelSearchMeta, setIntelSearchMeta] = useState(null);
  const [intelSearchError, setIntelSearchError] = useState(null);
  const [intelSearching, setIntelSearching] = useState(false);
  const [impactInputFiles, setImpactInputFiles] = useState('');
  const [impactResult, setImpactResult] = useState(null);
  const [impactLoading, setImpactLoading] = useState(false);
  const [impactError, setImpactError] = useState(null);

  const loadIntelligence = useCallback(async (repoId) => {
    if (!repoId) return;
    setIntelLoading(true);
    try {
      const data = await repositoryApi.getRepoIntelligence(repoId);
      setRepoIntelligence(normalizeIntelligenceOverview(data));
    } catch {
      setRepoIntelligence(null);
    } finally {
      setIntelLoading(false);
    }
  }, []);

  // Load operations, pull requests, and intelligence when selected repository changes
  useEffect(() => {
    if (selectedRepo?.id) {
      setModalTab('overview');
      setShowCreatePr(false);
      setPrPreview(null);
      setPrError(null);
      setNewPrTitle('');
      setNewPrBody('');
      setNewPrHead('');
      setNewPrBase(selectedRepo.default_branch || 'main');
      setNewPrDraft(false);

      // Reset intelligence state
      setIntelSearchQuery('');
      setIntelSearchResults(null);
      setIntelSearchMeta(null);
      setIntelSearchError(null);
      setImpactInputFiles('');
      setImpactResult(null);
      setImpactError(null);

      // Load intelligence
      loadIntelligence(selectedRepo.id);

      // Load operations
      setOperationsLoading(true);
      repositoryApi
        .getOperations(selectedRepo.id)
        .then((data) => {
          setRepoOperations(Array.isArray(data) ? data : data.results || []);
        })
        .catch(() => setRepoOperations([]))
        .finally(() => setOperationsLoading(false));

      // Load pull requests
      setPullsLoading(true);
      repositoryApi
        .getPullRequests(selectedRepo.id)
        .then((data) => {
          setPullRequests(Array.isArray(data) ? data : data.results || []);
        })
        .catch(() => setPullRequests([]))
        .finally(() => setPullsLoading(false));
    } else {
      setRepoOperations([]);
      setPullRequests([]);
      setRepoIntelligence(null);
    }
  }, [selectedRepo, loadIntelligence]);

  // Load initial data
  const loadData = useCallback(async () => {
    try {
      setLoading(true);
      setError(null);

      const [ghStatus, metrics, reposData] = await Promise.all([
        githubApi.getGitHubStatus().catch(() => ({ configured: false, connected: false })),
        repositoryApi.getSyncStatus().catch(() => null),
        repositoryApi.getRepositories({ page_size: 100 }).catch(() => ({ results: [] })),
      ]);

      setGitHubStatus(ghStatus);
      setSyncMetrics(metrics);
      setRepositories(reposData.results || []);
    } catch (err) {
      setError(err?.response?.data?.message || err.message || 'Failed to load repositories');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadData();
  }, [loadData]);

  // Handle manual sync
  const handleSync = async () => {
    try {
      setSyncing(true);
      setError(null);
      const res = await repositoryApi.syncRepositories();
      setNotification(`Synchronized ${res.total} repositories (${res.added} added, ${res.updated} updated, ${res.removed} removed).`);
      await loadData();
    } catch (err) {
      setError(err?.response?.data?.message || err?.response?.data?.detail || 'Failed to synchronize repositories from GitHub.');
    } finally {
      setSyncing(false);
    }
  };

  // Copy helper
  const handleCopy = (text, fieldName) => {
    if (!text) return;
    navigator.clipboard.writeText(text);
    setCopiedField(fieldName);
    setTimeout(() => setCopiedField(null), 2000);
  };

  // Pull Request handlers
  const handleSyncPr = async (number) => {
    if (!selectedRepo?.id) return;
    try {
      setSyncingPrNumber(number);
      setPrError(null);
      const updated = await repositoryApi.syncPullRequest(selectedRepo.id, number);
      setPullRequests((prev) =>
        prev.map((p) => (p.number === number ? updated : p))
      );
      setNotification(`Synchronized PR #${number} live state from GitHub.`);
    } catch (err) {
      setPrError(err?.response?.data?.message || err?.message || 'Failed to sync PR');
    } finally {
      setSyncingPrNumber(null);
    }
  };

  const handlePreviewPr = async () => {
    if (!selectedRepo?.id || !newPrHead) {
      setPrError('Head branch is required to preview pull request.');
      return;
    }
    try {
      setPreviewLoading(true);
      setPrError(null);
      const preview = await repositoryApi.previewPullRequest(selectedRepo.id, {
        head: newPrHead.trim(),
        base: (newPrBase || selectedRepo.default_branch || 'main').trim(),
      });
      setPrPreview(preview);
      if (!newPrTitle && preview.suggested_title) {
        setNewPrTitle(preview.suggested_title);
      }
      if (!newPrBody && preview.suggested_body) {
        setNewPrBody(preview.suggested_body);
      }
    } catch (err) {
      setPrError(err?.response?.data?.message || err?.response?.data?.error || 'Failed to generate PR preview.');
      setPrPreview(null);
    } finally {
      setPreviewLoading(false);
    }
  };

  const handleCreatePr = async (e) => {
    e?.preventDefault();
    if (!selectedRepo?.id || !newPrHead || !newPrTitle) {
      setPrError('Head branch and Title are required.');
      return;
    }
    try {
      setCreatingPr(true);
      setPrError(null);
      const payload = {
        title: newPrTitle.trim(),
        body: newPrBody,
        head: newPrHead.trim(),
        base: (newPrBase || selectedRepo.default_branch || 'main').trim(),
        draft: newPrDraft,
        preview_fingerprint: prPreview?.preview_fingerprint,
        approved: true,
      };
      const created = await repositoryApi.createPullRequest(selectedRepo.id, payload);
      setPullRequests((prev) => [created, ...prev]);
      setNotification(`Pull Request #${created.number} created successfully.`);
      setShowCreatePr(false);
      setPrPreview(null);
      setNewPrTitle('');
      setNewPrBody('');
      setNewPrHead('');
    } catch (err) {
      setPrError(err?.response?.data?.message || err?.response?.data?.detail || 'Failed to publish pull request to GitHub.');
    } finally {
      setCreatingPr(false);
    }
  };

  // Intelligence action handlers
  const handleTriggerIndex = async (force = false) => {
    if (!selectedRepo?.id) return;
    try {
      setIntelIndexing(true);
      await repositoryApi.triggerRepoIndex(selectedRepo.id, {
        reindex: force,
        force,
        inventory_complete: false,
      });
      setNotification(`Index triggered for ${selectedRepo.name}. Analyzing symbols and dependencies...`);
      await loadIntelligence(selectedRepo.id);
    } catch (err) {
      setNotification(
        `Failed to trigger index: ${err?.response?.data?.detail || err?.response?.data?.message || err.message}`
      );
    } finally {
      setIntelIndexing(false);
    }
  };

  const handleSearchIntelligence = async (e) => {
    if (e) e.preventDefault();
    if (!selectedRepo?.id || !intelSearchQuery.trim()) return;
    try {
      setIntelSearching(true);
      setIntelSearchError(null);
      const params = {
        q: intelSearchQuery.trim(),
        mode: intelSearchMode,
        type: 'all',
        limit: 15,
      };
      if (intelSymbolType && intelSymbolType !== 'all') {
        params.symbol_type = intelSymbolType;
      }
      const res = await repositoryApi.searchRepoIntelligence(selectedRepo.id, params);
      const normalizedResults = Array.isArray(res) ? res : res?.results || [];
      setIntelSearchResults(normalizedResults);
      setIntelSearchMeta(
        Array.isArray(res)
          ? {
              modeRequested: intelSearchMode,
              modeUsed: intelSearchMode,
              degraded: false,
              degradedReason: null,
            }
          : {
              modeRequested: res?.retrieval_mode || intelSearchMode,
              modeUsed: res?.retrieval_mode_used || res?.retrieval_mode || intelSearchMode,
              degraded: Boolean(res?.degraded),
              degradedReason: res?.degraded_reason || null,
              retrievalSummary: res?.retrieval_summary || null,
            }
      );
    } catch (err) {
      const msg =
        err?.response?.data?.message ||
        err?.response?.data?.detail ||
        err?.response?.data?.error ||
        err.message ||
        'Repository search failed.';
      setNotification(`Search error: ${msg}`);
      setIntelSearchError(msg);
      setIntelSearchMeta(null);
      setIntelSearchResults([]);
    } finally {
      setIntelSearching(false);
    }
  };

  const handleAnalyzeImpact = async (e) => {
    if (e) e.preventDefault();
    if (!selectedRepo?.id || !impactInputFiles.trim()) return;
    try {
      setImpactLoading(true);
      setImpactError(null);
      const files = impactInputFiles
        .split(/[\n,]+/)
        .map((f) => f.trim())
        .filter(Boolean);
      const res = await repositoryApi.analyzeImpact(selectedRepo.id, {
        changed_files: files,
      });
      setImpactResult(res);
    } catch (err) {
      setImpactError(
        err?.response?.data?.detail || err?.response?.data?.message || 'Impact analysis failed.'
      );
    } finally {
      setImpactLoading(false);
    }
  };

  // Extract unique languages for filter
  const availableLanguages = useMemo(() => {
    const langs = new Set();
    repositories.forEach((repo) => {
      if (repo.language) langs.add(repo.language);
    });
    return Array.from(langs).sort();
  }, [repositories]);

  // Filtered repositories
  const filteredRepositories = useMemo(() => {
    return repositories.filter((repo) => {
      // Visibility
      if (visibilityFilter === 'public' && repo.is_private) return false;
      if (visibilityFilter === 'private' && !repo.is_private) return false;

      // Language
      if (languageFilter !== 'all' && repo.language !== languageFilter) return false;

      // Search (name, full_name, description)
      if (searchQuery.trim()) {
        const query = searchQuery.toLowerCase().trim();
        const matchName = (repo.name || '').toLowerCase().includes(query);
        const matchFullName = (repo.full_name || '').toLowerCase().includes(query);
        const matchDesc = (repo.description || '').toLowerCase().includes(query);
        if (!matchName && !matchFullName && !matchDesc) return false;
      }

      return true;
    });
  }, [repositories, visibilityFilter, languageFilter, searchQuery]);

  return (
    <div className="flex flex-col gap-6 max-w-7xl">
      <Breadcrumb items={[{ label: 'Projects & Repositories' }]} />

      <PageHeader
        title="PROJECTS & REPOSITORIES"
        description="Connected code repositories, dependency graphs, and codebase indexes."
        badge={
          <Badge variant={repositories.length > 0 ? 'accent' : 'default'} dot={repositories.length > 0}>
            {repositories.length} ACTIVE
          </Badge>
        }
        actions={
          githubStatus?.connected ? (
            <Button
              variant="secondary"
              size="sm"
              onClick={handleSync}
              disabled={syncing}
              icon={<RefreshCw className={`w-3.5 h-3.5 ${syncing ? 'animate-spin' : ''}`} />}
            >
              {syncing ? 'SYNCING...' : 'SYNC GITHUB'}
            </Button>
          ) : null
        }
      />

      {/* Notification Banner */}
      {notification && (
        <div className="flex items-center justify-between p-3.5 bg-accent-primary/10 border border-accent-primary/30 rounded text-xs font-mono text-accent-highlight">
          <div className="flex items-center gap-2">
            <ShieldCheck className="w-4 h-4 text-accent-highlight shrink-0" />
            <span>{notification}</span>
          </div>
          <button
            onClick={() => setNotification(null)}
            className="text-text-secondary hover:text-text-primary uppercase tracking-wider text-[10px]"
          >
            DISMISS
          </button>
        </div>
      )}

      {/* Error Banner */}
      {error && (
        <div className="flex items-center justify-between p-3.5 bg-status-danger/10 border border-status-danger/30 rounded text-xs font-mono text-status-danger">
          <div className="flex items-center gap-2">
            <AlertCircle className="w-4 h-4 shrink-0" />
            <span>{error}</span>
          </div>
          <button
            onClick={() => setError(null)}
            className="text-text-secondary hover:text-text-primary uppercase tracking-wider text-[10px]"
          >
            DISMISS
          </button>
        </div>
      )}

      {/* Metrics Strip */}
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-4">
        <div className="bg-surface-elevated border border-border rounded p-4 flex flex-col gap-1">
          <span className="text-[10px] font-mono uppercase tracking-wider text-text-secondary">
            TOTAL REPOSITORIES
          </span>
          <span className="text-xl font-display font-semibold text-text-primary">
            {syncMetrics?.total_repositories ?? repositories.length}
          </span>
        </div>
        <div className="bg-surface-elevated border border-border rounded p-4 flex flex-col gap-1">
          <span className="text-[10px] font-mono uppercase tracking-wider text-text-secondary">
            PRIVATE CODEBASES
          </span>
          <span className="text-xl font-display font-semibold text-accent-highlight">
            {syncMetrics?.private_repositories ?? repositories.filter((r) => r.is_private).length}
          </span>
        </div>
        <div className="bg-surface-elevated border border-border rounded p-4 flex flex-col gap-1">
          <span className="text-[10px] font-mono uppercase tracking-wider text-text-secondary">
            PUBLIC CODEBASES
          </span>
          <span className="text-xl font-display font-semibold text-accent-secondary">
            {syncMetrics?.public_repositories ?? repositories.filter((r) => !r.is_private).length}
          </span>
        </div>
        <div className="bg-surface-elevated border border-border rounded p-4 flex flex-col gap-1">
          <span className="text-[10px] font-mono uppercase tracking-wider text-text-secondary">
            LAST SYNCHRONIZATION
          </span>
          <span className="text-xs font-mono text-text-secondary mt-1 truncate">
            {syncMetrics?.last_synced_at
              ? new Date(syncMetrics.last_synced_at).toLocaleTimeString()
              : 'Never'}
          </span>
        </div>
      </div>

      {/* Filter and Action Bar */}
      <div className="flex flex-col sm:flex-row gap-3 items-stretch sm:items-center justify-between bg-surface-elevated/40 border border-border rounded p-3">
        <div className="relative flex-1 max-w-md">
          <Input
            placeholder="Search repositories by name or description..."
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            className="w-full text-xs"
          />
        </div>

        <div className="flex items-center gap-2">
          {/* Visibility Toggle */}
          <div className="flex items-center border border-border rounded overflow-hidden text-xs font-mono">
            <button
              onClick={() => setVisibilityFilter('all')}
              className={`px-2.5 py-1.5 transition-colors ${
                visibilityFilter === 'all'
                  ? 'bg-accent-primary text-white font-semibold'
                  : 'bg-surface-elevated text-text-secondary hover:text-text-primary'
              }`}
            >
              ALL
            </button>
            <button
              onClick={() => setVisibilityFilter('private')}
              className={`px-2.5 py-1.5 transition-colors border-l border-border ${
                visibilityFilter === 'private'
                  ? 'bg-accent-primary text-white font-semibold'
                  : 'bg-surface-elevated text-text-secondary hover:text-text-primary'
              }`}
            >
              PRIVATE
            </button>
            <button
              onClick={() => setVisibilityFilter('public')}
              className={`px-2.5 py-1.5 transition-colors border-l border-border ${
                visibilityFilter === 'public'
                  ? 'bg-accent-primary text-white font-semibold'
                  : 'bg-surface-elevated text-text-secondary hover:text-text-primary'
              }`}
            >
              PUBLIC
            </button>
          </div>

          {/* Language Dropdown */}
          {availableLanguages.length > 0 && (
            <select
              value={languageFilter}
              onChange={(e) => setLanguageFilter(e.target.value)}
              className="bg-surface-elevated border border-border rounded text-xs font-mono px-2.5 py-1.5 text-text-secondary focus:outline-none focus:border-accent-primary"
            >
              <option value="all">LANG: ALL</option>
              {availableLanguages.map((lang) => (
                <option key={lang} value={lang}>
                  {lang.toUpperCase()}
                </option>
              ))}
            </select>
          )}
        </div>
      </div>

      {/* Main Content Area */}
      {loading ? (
        <div className="flex flex-col items-center justify-center py-16 gap-3">
          <LoadingSpinner size="lg" />
          <span className="text-xs font-mono text-text-secondary uppercase tracking-wider">
            Loading repositories from backend...
          </span>
        </div>
      ) : !githubStatus?.connected ? (
        <EmptyState
          icon={<FolderGit2 className="w-8 h-8 text-accent-secondary" />}
          title="GITHUB NOT CONNECTED"
          description="Authorize the NEX GitHub App in your Settings to automatically discover and synchronize repositories."
          actionLabel="Go to Settings"
          onAction={() => navigate('/settings')}
        />
      ) : repositories.length === 0 ? (
        <EmptyState
          icon={<FolderGit2 className="w-8 h-8 text-accent-primary" />}
          title="NO REPOSITORIES DISCOVERED"
          description="Your GitHub App is connected, but no repositories were found or synchronized yet. Trigger a sync to discover repositories."
          actionLabel={syncing ? 'SYNCING...' : 'Sync Repositories Now'}
          onAction={handleSync}
        />
      ) : filteredRepositories.length === 0 ? (
        <EmptyState
          icon={<Search className="w-8 h-8 text-text-secondary" />}
          title="NO MATCHING REPOSITORIES"
          description="No repositories matched your search query or visibility filter."
          actionLabel="Clear Filters"
          onAction={() => {
            setSearchQuery('');
            setVisibilityFilter('all');
            setLanguageFilter('all');
          }}
        />
      ) : (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>REPOSITORY</TableHead>
              <TableHead>VISIBILITY</TableHead>
              <TableHead>BRANCH</TableHead>
              <TableHead>LANGUAGE</TableHead>
              <TableHead>STATUS</TableHead>
              <TableHead className="text-right">ACTIONS</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {filteredRepositories.map((repo) => (
              <TableRow
                key={repo.id}
                onClick={() => setSelectedRepo(repo)}
                className="hover:bg-surface-elevated cursor-pointer"
              >
                <TableCell>
                  <div className="flex flex-col gap-0.5">
                    <div className="flex items-center gap-2">
                      <span className="font-semibold text-text-primary text-xs hover:text-accent-highlight transition-colors">
                        {repo.full_name}
                      </span>
                      {repo.is_archived && (
                        <span title="Archived">
                          <Archive className="w-3 h-3 text-status-warning" />
                        </span>
                      )}
                      {repo.is_fork && (
                        <span title="Fork">
                          <GitFork className="w-3 h-3 text-text-secondary" />
                        </span>
                      )}
                    </div>
                    {repo.description && (
                      <span className="text-[11px] text-text-secondary truncate max-w-md">
                        {repo.description}
                      </span>
                    )}
                  </div>
                </TableCell>
                <TableCell>
                  {repo.is_private ? (
                    <Badge variant="accent" size="sm" dot>
                      PRIVATE
                    </Badge>
                  ) : (
                    <Badge variant="cyan" size="sm">
                      PUBLIC
                    </Badge>
                  )}
                </TableCell>
                <TableCell>
                  <div className="flex items-center gap-1.5 text-text-secondary font-mono text-[11px]">
                    <GitBranch className="w-3 h-3 text-accent-secondary" />
                    <span>{repo.default_branch || 'main'}</span>
                  </div>
                </TableCell>
                <TableCell>
                  {repo.language ? (
                    <Badge variant="default" size="sm">
                      {repo.language}
                    </Badge>
                  ) : (
                    <span className="text-[11px] text-text-secondary font-mono">—</span>
                  )}
                </TableCell>
                <TableCell>
                  <Badge
                    variant={repo.sync_status === 'synced' ? 'success' : 'default'}
                    size="sm"
                  >
                    {repo.sync_status.toUpperCase()}
                  </Badge>
                </TableCell>
                <TableCell className="text-right" onClick={(e) => e.stopPropagation()}>
                  <div className="flex items-center justify-end gap-2">
                    <a
                      href={repo.html_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="p-1 text-text-secondary hover:text-accent-secondary transition-colors"
                      title="Open in GitHub"
                    >
                      <ExternalLink className="w-4 h-4" />
                    </a>
                  </div>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}

      {/* Repository Detail Modal */}
      {selectedRepo && (
        <Modal
          isOpen={Boolean(selectedRepo)}
          onClose={() => setSelectedRepo(null)}
          title={selectedRepo.full_name}
          description={selectedRepo.description || 'No description provided.'}
          maxWidth="max-w-3xl"
        >
          <div className="flex flex-col gap-4 text-xs font-mono">
            {/* Tab Navigation */}
            <div className="flex items-center justify-between border-b border-border pb-2.5">
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => setModalTab('overview')}
                  className={`px-3 py-1.5 text-xs font-mono font-semibold rounded transition-colors ${
                    modalTab === 'overview'
                      ? 'bg-accent-secondary/15 text-accent-secondary border border-accent-secondary/40'
                      : 'text-text-secondary hover:text-text-primary'
                  }`}
                >
                  OVERVIEW
                </button>
                <button
                  type="button"
                  onClick={() => setModalTab('operations')}
                  className={`px-3 py-1.5 text-xs font-mono font-semibold rounded transition-colors flex items-center gap-1.5 ${
                    modalTab === 'operations'
                      ? 'bg-accent-secondary/15 text-accent-secondary border border-accent-secondary/40'
                      : 'text-text-secondary hover:text-text-primary'
                  }`}
                >
                  <span>OPERATIONS</span>
                  <Badge variant="outline" size="sm">
                    {repoOperations.length}
                  </Badge>
                </button>
                <button
                  type="button"
                  onClick={() => setModalTab('pulls')}
                  className={`px-3 py-1.5 text-xs font-mono font-semibold rounded transition-colors flex items-center gap-1.5 ${
                    modalTab === 'pulls'
                      ? 'bg-accent-secondary/15 text-accent-secondary border border-accent-secondary/40'
                      : 'text-text-secondary hover:text-text-primary'
                  }`}
                >
                  <span>PULL REQUESTS</span>
                  <Badge variant="cyan" size="sm">
                    {pullRequests.length}
                  </Badge>
                </button>
                <button
                  type="button"
                  onClick={() => setModalTab('intelligence')}
                  className={`px-3 py-1.5 text-xs font-mono font-semibold rounded transition-colors flex items-center gap-1.5 ${
                    modalTab === 'intelligence'
                      ? 'bg-accent-secondary/15 text-accent-secondary border border-accent-secondary/40'
                      : 'text-text-secondary hover:text-text-primary'
                  }`}
                >
                  <Brain className="w-3.5 h-3.5" />
                  <span>INTELLIGENCE</span>
                  {repoIntelligence?.status && (
                    <Badge
                      variant={
                        repoIntelligence.status === 'completed'
                          ? 'success'
                          : repoIntelligence.status === 'indexing'
                          ? 'warning'
                          : 'default'
                      }
                      size="sm"
                    >
                      {repoIntelligence.status === 'completed' ? 'ACTIVE' : repoIntelligence.status.toUpperCase()}
                    </Badge>
                  )}
                </button>
              </div>

              <div className="flex items-center gap-2">
                {selectedRepo.is_private ? (
                  <Badge variant="accent" size="sm">
                    PRIVATE
                  </Badge>
                ) : (
                  <Badge variant="cyan" size="sm">
                    PUBLIC
                  </Badge>
                )}
                <Badge variant="outline" size="sm">
                  BRANCH: {selectedRepo.default_branch}
                </Badge>
              </div>
            </div>

            {/* TAB 1: OVERVIEW */}
            {modalTab === 'overview' && (
              <div className="flex flex-col gap-4">

            {/* Git Clone URLs */}
            <div className="flex flex-col gap-3">
              <span className="text-[11px] uppercase tracking-wider text-text-secondary font-semibold">
                REPOSITORY CLONE URLS
              </span>

              {/* HTTPS Clone */}
              <div className="flex items-center justify-between bg-bg-secondary border border-border rounded p-2.5">
                <div className="flex flex-col gap-0.5 truncate mr-2">
                  <span className="text-[10px] text-text-secondary uppercase">HTTPS</span>
                  <span className="text-xs text-text-primary select-all truncate">
                    {selectedRepo.clone_url || `https://github.com/${selectedRepo.full_name}.git`}
                  </span>
                </div>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() =>
                    handleCopy(
                      selectedRepo.clone_url || `https://github.com/${selectedRepo.full_name}.git`,
                      'https'
                    )
                  }
                  icon={
                    copiedField === 'https' ? (
                      <Check className="w-3.5 h-3.5 text-status-success" />
                    ) : (
                      <Copy className="w-3.5 h-3.5" />
                    )
                  }
                >
                  {copiedField === 'https' ? 'COPIED' : 'COPY'}
                </Button>
              </div>

              {/* SSH Clone */}
              <div className="flex items-center justify-between bg-bg-secondary border border-border rounded p-2.5">
                <div className="flex flex-col gap-0.5 truncate mr-2">
                  <span className="text-[10px] text-text-secondary uppercase">SSH</span>
                  <span className="text-xs text-text-primary select-all truncate">
                    {selectedRepo.ssh_url || `git@github.com:${selectedRepo.full_name}.git`}
                  </span>
                </div>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() =>
                    handleCopy(
                      selectedRepo.ssh_url || `git@github.com:${selectedRepo.full_name}.git`,
                      'ssh'
                    )
                  }
                  icon={
                    copiedField === 'ssh' ? (
                      <Check className="w-3.5 h-3.5 text-status-success" />
                    ) : (
                      <Copy className="w-3.5 h-3.5" />
                    )
                  }
                >
                  {copiedField === 'ssh' ? 'COPIED' : 'COPY'}
                </Button>
              </div>
            </div>

            {/* Metadata Grid */}
            <div className="grid grid-cols-2 gap-3 pt-3 border-t border-border">
              <div className="flex flex-col gap-0.5">
                <span className="text-[10px] text-text-secondary uppercase">GITHUB REPO ID</span>
                <span className="text-text-primary">{selectedRepo.github_repo_id}</span>
              </div>
              <div className="flex flex-col gap-0.5">
                <span className="text-[10px] text-text-secondary uppercase">OWNER</span>
                <span className="text-text-primary">{selectedRepo.owner_login}</span>
              </div>
              <div className="flex flex-col gap-0.5">
                <span className="text-[10px] text-text-secondary uppercase">INSTALLATION ID</span>
                <span className="text-text-primary">{selectedRepo.installation_id}</span>
              </div>
              <div className="flex flex-col gap-0.5">
                <span className="text-[10px] text-text-secondary uppercase">LAST SYNCHRONIZED</span>
                <span className="text-text-primary">
                  {selectedRepo.last_synced_at
                    ? new Date(selectedRepo.last_synced_at).toLocaleString()
                    : 'N/A'}
                </span>
              </div>
            </div>
          </div>
        )}

        {/* TAB 2: OPERATIONS */}
        {modalTab === 'operations' && (
          <div className="flex flex-col gap-3">
            <div className="flex items-center justify-between">
              <span className="text-[11px] uppercase tracking-wider text-text-secondary font-semibold">
                SAFE GIT OPERATIONS HISTORY
              </span>
              <span className="text-[10px] text-text-secondary">
                {repoOperations.length} recorded
              </span>
            </div>

            {operationsLoading ? (
              <div className="flex items-center justify-center p-6">
                <LoadingSpinner size="sm" />
                <span className="ml-2 text-text-secondary text-[11px]">Loading operations...</span>
              </div>
            ) : repoOperations.length === 0 ? (
              <div className="p-4 bg-bg-secondary rounded border border-border text-center text-text-secondary text-[11px]">
                No Git operations recorded yet for this repository. Perform safe operations via NEX CLI (
                <code className="text-accent-secondary">nex git stage</code>,{' '}
                <code className="text-accent-secondary">nex git commit</code>,{' '}
                <code className="text-accent-secondary">nex git push</code>).
              </div>
            ) : (
              <div className="flex flex-col gap-2 max-h-80 overflow-y-auto">
                {repoOperations.map((op) => (
                  <div
                    key={op.id}
                    className="flex items-center justify-between p-2.5 rounded bg-bg-secondary border border-border text-[11px]"
                  >
                    <div className="flex items-center gap-2">
                      <Badge
                        variant={
                          op.operation_type === 'push'
                            ? 'danger'
                            : op.operation_type === 'commit'
                            ? 'cyan'
                            : op.operation_type.startsWith('branch')
                            ? 'accent'
                            : 'default'
                        }
                        size="sm"
                      >
                        {op.operation_type.toUpperCase().replace('_', ' ')}
                      </Badge>
                      <span className="text-text-primary font-mono truncate max-w-[200px]">
                        {op.target_branch ||
                          (op.commit_sha ? op.commit_sha.substring(0, 7) : '') ||
                          (op.files?.length ? `${op.files.length} file(s)` : '—')}
                      </span>
                      {op.commit_message && (
                        <span className="text-text-secondary truncate max-w-[150px]" title={op.commit_message}>
                          "{op.commit_message}"
                        </span>
                      )}
                    </div>
                    <div className="flex items-center gap-2">
                      <Badge
                        variant={
                          op.status === 'completed'
                            ? 'success'
                            : op.status === 'simulated'
                            ? 'warning'
                            : 'default'
                        }
                        size="sm"
                      >
                        {op.status.toUpperCase()}
                      </Badge>
                      <span className="text-[10px] text-text-secondary">
                        {new Date(op.completed_at || op.created_at).toLocaleTimeString([], {
                          hour: '2-digit',
                          minute: '2-digit',
                        })}
                      </span>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        {/* TAB 3: PULL REQUESTS */}
        {modalTab === 'pulls' && (
          <div className="flex flex-col gap-3">
            <div className="flex items-center justify-between pb-1">
              <div className="flex items-center gap-2">
                <GitPullRequest className="w-4 h-4 text-accent-secondary" />
                <span className="text-[11px] uppercase tracking-wider text-text-secondary font-semibold">
                  GITHUB PULL REQUESTS
                </span>
                <Badge variant="cyan" size="sm">
                  {pullRequests.length}
                </Badge>
              </div>
              <div className="flex items-center gap-2">
                {showCreatePr ? (
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => {
                      setShowCreatePr(false);
                      setPrPreview(null);
                      setPrError(null);
                    }}
                  >
                    Cancel
                  </Button>
                ) : (
                  <>
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => {
                        if (selectedRepo?.id) {
                          setPullsLoading(true);
                          repositoryApi
                            .getPullRequests(selectedRepo.id)
                            .then((data) => setPullRequests(Array.isArray(data) ? data : data.results || []))
                            .finally(() => setPullsLoading(false));
                        }
                      }}
                      icon={<RefreshCw className={`w-3 h-3 ${pullsLoading ? 'animate-spin' : ''}`} />}
                    >
                      Refresh
                    </Button>
                    <Button
                      variant="primary"
                      size="sm"
                      onClick={() => {
                        setShowCreatePr(true);
                        setPrPreview(null);
                        setPrError(null);
                      }}
                      icon={<Plus className="w-3.5 h-3.5" />}
                    >
                      New Pull Request
                    </Button>
                  </>
                )}
              </div>
            </div>

            {prError && (
              <div className="p-2.5 bg-status-danger/10 border border-status-danger/30 rounded text-status-danger text-[11px] flex items-center gap-2">
                <AlertCircle className="w-4 h-4 shrink-0" />
                <span>{prError}</span>
              </div>
            )}

            {/* Create Pull Request Form */}
            {showCreatePr ? (
              <form onSubmit={handleCreatePr} className="flex flex-col gap-3 p-3.5 bg-bg-secondary rounded border border-border">
                <span className="text-xs font-semibold text-text-primary uppercase tracking-wide">
                  Open Pull Request
                </span>

                {/* Branch selectors */}
                <div className="grid grid-cols-2 gap-3">
                  <div className="flex flex-col gap-1">
                    <label className="text-[10px] uppercase text-text-secondary font-semibold">
                      Head Branch (Source) *
                    </label>
                    <Input
                      placeholder="e.g. feature/my-branch"
                      value={newPrHead}
                      onChange={(e) => setNewPrHead(e.target.value)}
                      className="font-mono text-xs"
                    />
                  </div>
                  <div className="flex flex-col gap-1">
                    <label className="text-[10px] uppercase text-text-secondary font-semibold">
                      Base Branch (Target)
                    </label>
                    <Input
                      placeholder={selectedRepo.default_branch || 'main'}
                      value={newPrBase}
                      onChange={(e) => setNewPrBase(e.target.value)}
                      className="font-mono text-xs"
                    />
                  </div>
                </div>

                <div className="flex items-center gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={!newPrHead || previewLoading}
                    onClick={handlePreviewPr}
                    icon={previewLoading ? <LoadingSpinner size="sm" /> : <GitBranch className="w-3.5 h-3.5" />}
                  >
                    {previewLoading ? 'Comparing...' : 'Preview Changes'}
                  </Button>
                  <span className="text-[10px] text-text-secondary">
                    Compare commits and generate cryptographic fingerprint
                  </span>
                </div>

                {/* Preview comparison banner */}
                {prPreview && (
                  <div className="p-3 bg-bg-primary rounded border border-accent-secondary/30 flex flex-col gap-2">
                    <div className="flex items-center justify-between">
                      <span className="text-[11px] font-semibold text-accent-secondary uppercase">
                        Preview Comparison
                      </span>
                      <Badge
                        variant={prPreview.has_conflicts ? 'danger' : 'success'}
                        size="sm"
                      >
                        {prPreview.has_conflicts ? 'CONFLICTS' : 'CLEAN'}
                      </Badge>
                    </div>
                    <div className="flex items-center gap-4 text-[11px] text-text-secondary">
                      <span>Commits: <strong className="text-text-primary">{prPreview.commits?.length || 0}</strong></span>
                      <span>
                        Changes: <strong className="text-status-success">+{prPreview.additions || 0}</strong> / <strong className="text-status-danger">-{prPreview.deletions || 0}</strong> across {prPreview.changed_files?.length || 0} file(s)
                      </span>
                    </div>
                    {prPreview.changed_files?.length > 0 && (
                      <div className="flex flex-wrap gap-1 pt-1">
                        {prPreview.changed_files.slice(0, 4).map((f) => (
                          <Badge key={f.filename} variant="default" size="sm">
                            {f.filename}
                          </Badge>
                        ))}
                        {prPreview.changed_files.length > 4 && (
                          <span className="text-[10px] text-text-secondary self-center">
                            +{prPreview.changed_files.length - 4} more
                          </span>
                        )}
                      </div>
                    )}
                  </div>
                )}

                {/* PR Title */}
                <div className="flex flex-col gap-1">
                  <label className="text-[10px] uppercase text-text-secondary font-semibold">
                    Title *
                  </label>
                  <Input
                    placeholder="Pull request title"
                    value={newPrTitle}
                    onChange={(e) => setNewPrTitle(e.target.value)}
                    className="font-mono text-xs"
                  />
                </div>

                {/* PR Description Body */}
                <div className="flex flex-col gap-1">
                  <label className="text-[10px] uppercase text-text-secondary font-semibold">
                    Description
                  </label>
                  <textarea
                    rows={3}
                    placeholder="Describe your changes..."
                    value={newPrBody}
                    onChange={(e) => setNewPrBody(e.target.value)}
                    className="bg-bg-primary border border-border rounded p-2 text-xs font-mono text-text-primary focus:outline-none focus:border-accent-secondary"
                  />
                </div>

                {/* Draft Mode Checkbox */}
                <label className="flex items-center gap-2 cursor-pointer select-none">
                  <input
                    type="checkbox"
                    checked={newPrDraft}
                    onChange={(e) => setNewPrDraft(e.target.checked)}
                    className="rounded border-border text-accent-secondary focus:ring-0"
                  />
                  <span className="text-[11px] text-text-secondary">Create as Draft Pull Request</span>
                </label>

                {/* Submit Actions */}
                <div className="flex items-center justify-end gap-2 pt-2 border-t border-border">
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    onClick={() => {
                      setShowCreatePr(false);
                      setPrPreview(null);
                    }}
                  >
                    Cancel
                  </Button>
                  <Button
                    type="submit"
                    variant="primary"
                    size="sm"
                    disabled={creatingPr || !newPrHead || !newPrTitle}
                    icon={creatingPr ? <LoadingSpinner size="sm" /> : <GitPullRequest className="w-3.5 h-3.5" />}
                  >
                    {creatingPr ? 'Publishing...' : 'Create Pull Request'}
                  </Button>
                </div>
              </form>
            ) : (
              /* PR List */
              <div>
                {pullsLoading ? (
                  <div className="flex items-center justify-center p-6">
                    <LoadingSpinner size="sm" />
                    <span className="ml-2 text-text-secondary text-[11px]">Loading pull requests...</span>
                  </div>
                ) : pullRequests.length === 0 ? (
                  <div className="p-4 bg-bg-secondary rounded border border-border text-center text-text-secondary text-[11px]">
                    No pull requests found for this repository. Create one using the button above or run{' '}
                    <code className="text-accent-secondary">nex pr</code> in your CLI.
                  </div>
                ) : (
                  <div className="flex flex-col gap-2 max-h-80 overflow-y-auto">
                    {pullRequests.map((pr) => {
                      const isDraft = pr.draft;
                      const st = (pr.state || 'open').toUpperCase();
                      const badgeVariant = isDraft
                        ? 'warning'
                        : st === 'OPEN'
                        ? 'success'
                        : st === 'MERGED'
                        ? 'accent'
                        : 'danger';

                      return (
                        <div
                          key={pr.id}
                          className="flex flex-col gap-1.5 p-3 rounded bg-bg-secondary border border-border text-[11px]"
                        >
                          <div className="flex items-center justify-between">
                            <div className="flex items-center gap-2">
                              <span className="text-accent-secondary font-bold font-mono">
                                #{pr.number}
                              </span>
                              <span className="text-text-primary font-semibold truncate max-w-sm">
                                {pr.title}
                              </span>
                              <Badge variant={badgeVariant} size="sm">
                                {isDraft ? 'DRAFT' : st}
                              </Badge>
                            </div>
                            <div className="flex items-center gap-1.5">
                              <Button
                                variant="outline"
                                size="sm"
                                onClick={() => handleSyncPr(pr.number)}
                                disabled={syncingPrNumber === pr.number}
                                icon={
                                  <RefreshCw
                                    className={`w-3 h-3 ${syncingPrNumber === pr.number ? 'animate-spin' : ''}`}
                                  />
                                }
                              >
                                Sync
                              </Button>
                              {pr.html_url && (
                                <a
                                  href={pr.html_url}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  className="p-1.5 text-text-secondary hover:text-accent-secondary transition-colors"
                                  title="Open on GitHub"
                                >
                                  <ExternalLink className="w-3.5 h-3.5" />
                                </a>
                              )}
                            </div>
                          </div>

                          <div className="flex items-center gap-3 text-text-secondary text-[10px]">
                            <span className="flex items-center gap-1 font-mono">
                              <span className="text-accent-highlight">{pr.head_branch}</span>
                              <ArrowRight className="w-3 h-3" />
                              <span className="text-accent-secondary">{pr.base_branch}</span>
                            </span>
                            {pr.author_username && (
                              <span>@{pr.author_username}</span>
                            )}
                            <span>
                              {pr.additions !== undefined && pr.deletions !== undefined ? (
                                <span>
                                  <strong className="text-status-success">+{pr.additions}</strong> /{' '}
                                  <strong className="text-status-danger">-{pr.deletions}</strong> in{' '}
                                  {pr.changed_files_count || 0} file(s)
                                </span>
                              ) : null}
                            </span>
                            <span className="ml-auto">
                              {new Date(pr.github_updated_at || pr.updated_at).toLocaleDateString()}
                            </span>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        {/* TAB 4: REPOSITORY INTELLIGENCE */}
        {modalTab === 'intelligence' && (
          <div className="flex flex-col gap-4">
            {/* Indexing Status Header */}
            <div className="flex items-center justify-between p-3 bg-bg-secondary rounded border border-border">
              <div className="flex items-center gap-3">
                <div className="p-2 bg-accent-secondary/10 border border-accent-secondary/30 rounded">
                  <Brain className="w-5 h-5 text-accent-secondary" />
                </div>
                <div className="flex flex-col">
                  <div className="flex items-center gap-2">
                    <span className="font-semibold text-text-primary text-xs uppercase tracking-wide">
                      Repository Intelligence Index
                    </span>
                    <Badge
                      variant={
                        repoIntelligence?.status === 'completed'
                          ? 'success'
                          : repoIntelligence?.status === 'indexing'
                          ? 'warning'
                          : repoIntelligence?.status === 'failed'
                          ? 'danger'
                          : 'default'
                      }
                      size="sm"
                    >
                      {(repoIntelligence?.displayStatus || repoIntelligence?.status || 'NOT_INDEXED').toUpperCase()}
                    </Badge>
                    {repoIntelligence?.index_version > 0 && (
                      <Badge variant="outline" size="sm">
                        v{repoIntelligence.index_version}
                      </Badge>
                    )}
                  </div>
                  <span className="text-[10px] text-text-secondary">
                    {repoIntelligence?.last_indexed_at
                      ? `Last indexed ${new Date(repoIntelligence.last_indexed_at).toLocaleString()}`
                      : 'Code intelligence not yet generated.'}
                  </span>
                </div>
              </div>

              <div className="flex items-center gap-2">
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => loadIntelligence(selectedRepo.id)}
                  disabled={intelLoading}
                  icon={<RefreshCw className={`w-3 h-3 ${intelLoading ? 'animate-spin' : ''}`} />}
                >
                  Refresh
                </Button>
                <Button
                  variant="primary"
                  size="sm"
                  onClick={() => handleTriggerIndex(false)}
                  disabled={intelIndexing || repoIntelligence?.status === 'indexing'}
                  icon={intelIndexing ? <LoadingSpinner size="sm" /> : <Play className="w-3 h-3" />}
                >
                  {intelIndexing || repoIntelligence?.status === 'indexing'
                    ? 'Indexing...'
                    : repoIntelligence?.status === 'completed'
                    ? 'Reindex'
                    : 'Start Indexing'}
                </Button>
              </div>
            </div>

            {intelLoading ? (
              <div className="flex items-center justify-center p-8">
                <LoadingSpinner size="md" />
                <span className="ml-2 text-text-secondary text-xs">Loading intelligence data...</span>
              </div>
            ) : !repoIntelligence || ['pending', 'not_indexed', 'failed'].includes(repoIntelligence.status) ? (
              <div className="p-6 bg-bg-secondary rounded border border-border text-center flex flex-col items-center gap-3">
                <Brain className="w-10 h-10 text-text-secondary/40" />
                <div className="flex flex-col gap-1 max-w-md">
                  <span className="font-semibold text-text-primary text-xs uppercase">
                    {repoIntelligence?.status === 'failed'
                      ? 'Indexing Failed'
                      : 'Codebase Intelligence Unindexed'}
                  </span>
                  <p className="text-[11px] text-text-secondary">
                    {repoIntelligence?.status === 'failed'
                      ? `Error: ${repoIntelligence.error_message || 'Unknown failure'}. Click Reindex to retry.`
                      : 'Index this repository to extract AST code symbols (classes, functions, methods), analyze dependency trees, detect circular imports, and run semantic vector search.'}
                  </p>
                </div>
                <Button
                  variant="primary"
                  size="sm"
                  onClick={() => handleTriggerIndex(true)}
                  disabled={intelIndexing}
                  icon={<Play className="w-3.5 h-3.5" />}
                >
                  {intelIndexing ? 'Indexing...' : 'Index Codebase Now'}
                </Button>
              </div>
            ) : (
              <div className="flex flex-col gap-4">
                {/* Stats Grid */}
                <div className="grid grid-cols-4 gap-3">
                  <div className="p-2.5 bg-bg-secondary rounded border border-border flex flex-col gap-0.5">
                    <span className="text-[10px] text-text-secondary uppercase">INDEXED FILES</span>
                    <span className="text-sm font-bold text-text-primary">
                      {repoIntelligence.stats?.total_files || 0}
                    </span>
                  </div>
                  <div className="p-2.5 bg-bg-secondary rounded border border-border flex flex-col gap-0.5">
                    <span className="text-[10px] text-text-secondary uppercase">AST SYMBOLS</span>
                    <span className="text-sm font-bold text-accent-secondary">
                      {repoIntelligence.stats?.total_symbols || 0}
                    </span>
                  </div>
                  <div className="p-2.5 bg-bg-secondary rounded border border-border flex flex-col gap-0.5">
                    <span className="text-[10px] text-text-secondary uppercase">DEPENDENCIES</span>
                    <span className="text-sm font-bold text-text-primary">
                      {repoIntelligence.stats?.total_dependencies || 0}
                    </span>
                  </div>
                  <div className="p-2.5 bg-bg-secondary rounded border border-border flex flex-col gap-0.5">
                    <span className="text-[10px] text-text-secondary uppercase">VECTOR CHUNKS</span>
                    <span className="text-sm font-bold text-accent-highlight">
                      {repoIntelligence.stats?.embedded_chunks ?? repoIntelligence.stats?.total_chunks ?? 0}
                    </span>
                  </div>
                </div>

                {/* Structure & Architecture Overview */}
                <div className="grid grid-cols-2 gap-3">
                  {/* Languages & Frameworks */}
                  <div className="p-3 bg-bg-secondary rounded border border-border flex flex-col gap-2">
                    <span className="text-[11px] font-semibold text-text-secondary uppercase tracking-wide flex items-center gap-1.5">
                      <FileCode className="w-3.5 h-3.5 text-accent-secondary" />
                      Languages & Frameworks
                    </span>
                    <div className="flex flex-wrap gap-1.5">
                      {Object.keys(repoIntelligence.structure?.languages || {}).map((lang) => (
                        <Badge key={lang} variant="cyan" size="sm">
                          {repoIntelligence.structure.languages[lang] !== null
                            ? `${lang} (${repoIntelligence.structure.languages[lang]} files)`
                            : lang}
                        </Badge>
                      ))}
                      {(repoIntelligence.structure?.frameworks || []).map((fw) => (
                        <Badge key={fw} variant="accent" size="sm">
                          {fw}
                        </Badge>
                      ))}
                      {Object.keys(repoIntelligence.structure?.languages || {}).length === 0 && (
                        <span className="text-[10px] text-text-secondary">None detected</span>
                      )}
                    </div>
                    {repoIntelligence.structure?.entry_points?.length > 0 && (
                      <div className="pt-2 border-t border-border flex flex-col gap-1">
                        <span className="text-[10px] text-text-secondary uppercase">Entry Points:</span>
                        <div className="flex flex-wrap gap-1">
                          {repoIntelligence.structure.entry_points.map((ep) => (
                            <span
                              key={ep}
                              className="text-[10px] font-mono text-accent-secondary bg-bg-primary px-1.5 py-0.5 rounded border border-border"
                            >
                              {ep}
                            </span>
                          ))}
                        </div>
                      </div>
                    )}
                  </div>

                  {/* Architecture Layers */}
                  <div className="p-3 bg-bg-secondary rounded border border-border flex flex-col gap-2">
                    <span className="text-[11px] font-semibold text-text-secondary uppercase tracking-wide flex items-center gap-1.5">
                      <Layers className="w-3.5 h-3.5 text-accent-highlight" />
                      Architecture Layers
                    </span>
                    <div className="grid grid-cols-2 gap-1.5">
                      {Object.entries(repoIntelligence.architecture || {}).map(([layer, info]) => (
                        <div
                          key={layer}
                          className="p-1.5 bg-bg-primary rounded border border-border flex items-center justify-between text-[10px]"
                        >
                          <span className="uppercase font-semibold text-text-primary">{layer}</span>
                          <Badge variant="outline" size="sm">
                            {info.file_count || 0} files
                          </Badge>
                        </div>
                      ))}
                    </div>
                  </div>
                </div>

                {/* Circular Dependencies Alert (if any) */}
                {repoIntelligence.circular_dependencies?.length > 0 && (
                  <div className="p-3 bg-status-danger/10 border border-status-danger/30 rounded flex flex-col gap-2">
                    <div className="flex items-center gap-2 text-status-danger font-semibold text-[11px]">
                      <AlertTriangle className="w-4 h-4 shrink-0" />
                      <span>{repoIntelligence.circular_dependencies.length} Circular Dependency Cycle(s) Detected</span>
                    </div>
                    <div className="flex flex-col gap-1">
                      {repoIntelligence.circular_dependencies.map((c, i) => (
                        <div
                          key={i}
                          className="text-[10px] font-mono text-status-danger/90 bg-bg-primary/50 p-1.5 rounded"
                        >
                          {c.cycle?.join(' → ')}
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {/* Hybrid Code & Symbol Search */}
                <div role="search" className="p-3.5 bg-bg-secondary rounded border border-border flex flex-col gap-3">
                  <div className="flex items-center justify-between">
                    <h3
                      id="intel-search-heading"
                      className="text-[11px] font-semibold text-text-primary uppercase tracking-wide flex items-center gap-1.5"
                    >
                      <Search className="w-3.5 h-3.5 text-accent-secondary" aria-hidden="true" />
                      Search Code & AST Symbols
                    </h3>
                    <span className="text-[10px] text-text-secondary">
                      pgvector semantic + PostgreSQL FTS + RRF
                    </span>
                  </div>

                  <form
                    onSubmit={handleSearchIntelligence}
                    aria-labelledby="intel-search-heading"
                    className="flex flex-wrap gap-2"
                  >
                    <label htmlFor="intel-search-query" className="sr-only">
                      Search repository code and symbols
                    </label>
                    <Input
                      id="intel-search-query"
                      name="q"
                      type="search"
                      autoCorrect="off"
                      autoCapitalize="none"
                      spellCheck={false}
                      enterKeyHint="search"
                      placeholder="Search functions, classes, docstrings, or concepts..."
                      value={intelSearchQuery}
                      onChange={(e) => setIntelSearchQuery(e.target.value)}
                      className="font-mono text-xs flex-1 min-w-[200px]"
                    />
                    <label htmlFor="intel-search-mode" className="sr-only">
                      Retrieval mode
                    </label>
                    <select
                      id="intel-search-mode"
                      name="mode"
                      value={intelSearchMode}
                      onChange={(e) => setIntelSearchMode(e.target.value)}
                      aria-label="Retrieval mode"
                      className="bg-bg-primary border border-border rounded px-2 text-xs text-text-primary font-mono focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent-secondary focus-visible:outline-offset-2"
                    >
                      <option value="hybrid">HYBRID (RRF)</option>
                      <option value="semantic">SEMANTIC</option>
                      <option value="lexical">LEXICAL (FTS)</option>
                    </select>
                    <label htmlFor="intel-symbol-type" className="sr-only">
                      Filter by symbol type
                    </label>
                    <select
                      id="intel-symbol-type"
                      name="symbol_type"
                      value={intelSymbolType}
                      onChange={(e) => setIntelSymbolType(e.target.value)}
                      aria-label="Filter by symbol type"
                      className="bg-bg-primary border border-border rounded px-2 text-xs text-text-primary font-mono focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent-secondary focus-visible:outline-offset-2"
                    >
                      <option value="all">ALL TYPES</option>
                      <option value="class">CLASSES</option>
                      <option value="function">FUNCTIONS</option>
                      <option value="method">METHODS</option>
                    </select>
                    <Button
                      type="submit"
                      variant="primary"
                      size="sm"
                      disabled={intelSearching || !intelSearchQuery.trim()}
                      icon={intelSearching ? <LoadingSpinner size="sm" /> : <Search className="w-3.5 h-3.5" />}
                    >
                      {intelSearching ? 'Searching...' : 'Search'}
                    </Button>
                  </form>

                  {/* Explicit error alert */}
                  {intelSearchError && (
                    <div
                      role="alert"
                      className="p-2 bg-status-danger/10 border border-status-danger/30 rounded text-[11px] text-status-danger flex items-center gap-2"
                    >
                      <AlertCircle className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                      <span>{intelSearchError}</span>
                    </div>
                  )}

                  {/* Explicit degraded banner when semantic fallback occurred */}
                  {intelSearchMeta?.degraded && (
                    <div
                      role="status"
                      aria-live="polite"
                      className="p-2 bg-status-warning/10 border border-status-warning/30 rounded text-[11px] text-status-warning flex items-center gap-2"
                    >
                      <AlertTriangle className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                      <span>
                        Semantic vector search degraded ({intelSearchMeta.modeUsed} fallback):{' '}
                        {intelSearchMeta.degradedReason || 'Query embedding unavailable'}
                      </span>
                    </div>
                  )}

                  {/* Search Results */}
                  {intelSearchResults !== null && !intelSearchError && (
                    <div className="flex flex-col gap-2 pt-2 border-t border-border">
                      <div className="flex items-center justify-between" role="status" aria-live="polite">
                        <span className="text-[10px] text-text-secondary uppercase">
                          {intelSearchResults.length} result(s) found
                          {intelSearchMeta?.modeUsed ? ` · mode: ${intelSearchMeta.modeUsed.toUpperCase()}` : ''}
                        </span>
                      </div>
                      {intelSearchResults.length === 0 ? (
                        <span className="text-[11px] text-text-secondary italic">
                          No matching symbols or chunks found.
                        </span>
                      ) : (
                        <ul
                          aria-label="Search results"
                          className="flex flex-col gap-1.5 max-h-60 overflow-y-auto list-none p-0 m-0"
                        >
                          {intelSearchResults.map((res, idx) => (
                            <li
                              key={res.id || idx}
                              className="p-2 bg-bg-primary rounded border border-border flex flex-col gap-1 text-[11px]"
                            >
                              <div className="flex items-center justify-between gap-2">
                                <div className="flex items-center gap-1.5 flex-wrap">
                                  <Badge
                                    variant={
                                      res.result_type === 'symbol'
                                        ? 'accent'
                                        : 'cyan'
                                    }
                                    size="sm"
                                  >
                                    {(res.symbol_type || res.kind || res.result_type || 'code').toUpperCase()}
                                  </Badge>
                                  {res.retrieval_source && (
                                    <Badge variant="outline" size="sm">
                                      {String(res.retrieval_source).toUpperCase()}
                                    </Badge>
                                  )}
                                  <span className="font-bold text-text-primary font-mono">
                                    {res.name || res.file_path}
                                  </span>
                                </div>
                                <div className="flex items-center gap-2 shrink-0">
                                  {typeof res.score === 'number' && (
                                    <span className="text-[10px] font-mono text-accent-secondary">
                                      score {res.score.toFixed(3)}
                                    </span>
                                  )}
                                  <span className="text-[10px] text-text-secondary font-mono">
                                    {res.file_path}:{res.start_line || 1}
                                    {res.end_line && res.end_line !== res.start_line ? `-${res.end_line}` : ''}
                                  </span>
                                </div>
                              </div>
                              {res.docstring && (
                                <p className="text-[10px] text-text-secondary italic line-clamp-2">
                                  {res.docstring}
                                </p>
                              )}
                              {res.snippet && (
                                <pre className="text-[10px] font-mono text-text-primary bg-bg-secondary p-1 rounded overflow-x-auto max-h-24">
                                  {res.snippet}
                                </pre>
                              )}
                            </li>
                          ))}
                        </ul>
                      )}
                    </div>
                  )}
                </div>

                {/* Change Impact Simulator */}
                <div className="p-3.5 bg-bg-secondary rounded border border-border flex flex-col gap-3">
                  <div className="flex items-center justify-between">
                    <span className="text-[11px] font-semibold text-text-primary uppercase tracking-wide flex items-center gap-1.5">
                      <Activity className="w-3.5 h-3.5 text-accent-highlight" />
                      Change Impact Simulator
                    </span>
                    <span className="text-[10px] text-text-secondary">Downstream blast radius analysis</span>
                  </div>

                  <form onSubmit={handleAnalyzeImpact} className="flex flex-col gap-2">
                    <Input
                      placeholder="e.g. apps/backend/models.py, apps/api/router.py"
                      value={impactInputFiles}
                      onChange={(e) => setImpactInputFiles(e.target.value)}
                      className="font-mono text-xs"
                    />
                    <div className="flex items-center justify-between">
                      <span className="text-[10px] text-text-secondary">
                        Enter comma-separated file paths relative to repository root
                      </span>
                      <Button
                        type="submit"
                        variant="secondary"
                        size="sm"
                        disabled={impactLoading || !impactInputFiles.trim()}
                        icon={impactLoading ? <LoadingSpinner size="sm" /> : <Network className="w-3.5 h-3.5" />}
                      >
                        {impactLoading ? 'Analyzing...' : 'Simulate Blast Radius'}
                      </Button>
                    </div>
                  </form>

                  {impactError && (
                    <div className="p-2 bg-status-danger/10 border border-status-danger/30 rounded text-status-danger text-[11px] flex items-center gap-2">
                      <AlertCircle className="w-3.5 h-3.5 shrink-0" />
                      <span>{impactError}</span>
                    </div>
                  )}

                  {impactResult && (
                    <div className="p-3 bg-bg-primary rounded border border-accent-secondary/30 flex flex-col gap-2.5">
                      <div className="flex items-center justify-between">
                        <span className="text-[11px] font-semibold text-accent-secondary uppercase">
                          Blast Radius Summary
                        </span>
                        <Badge
                          variant={
                            impactResult.blast_radius_score > 10
                              ? 'danger'
                              : impactResult.blast_radius_score > 3
                              ? 'warning'
                              : 'success'
                          }
                          size="sm"
                        >
                          SCORE: {impactResult.blast_radius_score || 0}
                        </Badge>
                      </div>

                      <div className="grid grid-cols-3 gap-2 text-[10px]">
                        <div className="p-2 bg-bg-secondary rounded border border-border flex flex-col">
                          <span className="text-text-secondary uppercase">Directly Affected</span>
                          <span className="font-bold text-text-primary text-xs">
                            {impactResult.affected_files?.length || 0} files
                          </span>
                        </div>
                        <div className="p-2 bg-bg-secondary rounded border border-border flex flex-col">
                          <span className="text-text-secondary uppercase">Affected Tests</span>
                          <span className="font-bold text-status-warning text-xs">
                            {impactResult.affected_tests?.length || 0} tests
                          </span>
                        </div>
                        <div className="p-2 bg-bg-secondary rounded border border-border flex flex-col">
                          <span className="text-text-secondary uppercase">API Boundaries</span>
                          <span className="font-bold text-accent-highlight text-xs">
                            {impactResult.affected_api_boundaries?.length || 0} routes
                          </span>
                        </div>
                      </div>

                      {impactResult.affected_files?.length > 0 && (
                        <div className="flex flex-col gap-1 text-[10px]">
                          <span className="text-text-secondary uppercase font-semibold">Affected Files:</span>
                          <div className="flex flex-wrap gap-1 max-h-24 overflow-y-auto">
                            {impactResult.affected_files.map((f) => (
                              <span
                                key={f}
                                className="font-mono text-text-primary bg-bg-secondary px-1.5 py-0.5 rounded border border-border"
                              >
                                {f}
                              </span>
                            ))}
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              </div>
            )}
          </div>
        )}

            {/* Modal Actions */}
            <div className="flex items-center justify-between pt-4 border-t border-border">
              <a
                href={selectedRepo.html_url}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1.5 text-accent-secondary hover:text-accent-highlight text-xs font-semibold"
              >
                <span>Open in GitHub</span>
                <ExternalLink className="w-3.5 h-3.5" />
              </a>
              <Button variant="secondary" size="sm" onClick={() => setSelectedRepo(null)}>
                Close
              </Button>
            </div>
          </div>
        </Modal>
      )}
    </div>
  );
}

export default ProjectsPage;
