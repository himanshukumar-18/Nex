import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, fireEvent, waitFor } from '@testing-library/react';
import ProjectsPage from '@/pages/ProjectsPage';
import { renderWithProviders } from './test-utils';
import { githubApi, repositoryApi } from '@/services';

vi.mock('@/services/githubApi', () => ({
  getGitHubStatus: vi.fn(),
  default: {
    getGitHubStatus: vi.fn(),
  },
}));

vi.mock('@/services/repositoryApi', () => {
  const mockApi = {
    getRepositories: vi.fn(),
    getRepository: vi.fn(),
    syncRepositories: vi.fn(),
    getSyncStatus: vi.fn(),
    getOperations: vi.fn(),
    recordOperation: vi.fn(),
    getPullRequests: vi.fn(),
    getPullRequest: vi.fn(),
    previewPullRequest: vi.fn(),
    createPullRequest: vi.fn(),
    syncPullRequest: vi.fn(),
    getRepoIntelligence: vi.fn(),
    getRepoIndexStatus: vi.fn(),
    triggerRepoIndex: vi.fn(),
    searchRepoIntelligence: vi.fn(),
    getRepoSymbols: vi.fn(),
    getRepoDependencies: vi.fn(),
    analyzeImpact: vi.fn(),
  };
  return {
    ...mockApi,
    default: mockApi,
  };
});

const mockRepos = [
  {
    id: 'repo-intel-1',
    github_repo_id: 2001,
    name: 'intel-service',
    full_name: 'nex-team/intel-service',
    owner_login: 'nex-team',
    description: 'Repository intelligence core',
    is_private: true,
    is_archived: false,
    default_branch: 'main',
    language: 'Python',
    html_url: 'https://github.com/nex-team/intel-service',
    clone_url: 'https://github.com/nex-team/intel-service.git',
    ssh_url: 'git@github.com:nex-team/intel-service.git',
    sync_status: 'synced',
  },
];

describe('ProjectsPage — Repository Intelligence Integration', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    githubApi.getGitHubStatus.mockResolvedValue({ configured: true, connected: true });
    repositoryApi.getSyncStatus.mockResolvedValue({ total_repositories: 1, last_synced_at: '2026-11-24T10:00:00Z' });
    repositoryApi.getRepositories.mockResolvedValue({ count: 1, results: mockRepos });
    repositoryApi.getOperations.mockResolvedValue([]);
    repositoryApi.getPullRequests.mockResolvedValue([]);
  });

  it('renders repository intelligence tab with status and architecture metrics', async () => {
    repositoryApi.getRepoIntelligence.mockResolvedValue({
      status: 'completed',
      index_version: 1,
      last_indexed_at: '2026-11-24T10:30:00Z',
      stats: {
        total_files: 24,
        total_symbols: 78,
        total_dependencies: 45,
        total_chunks: 52,
      },
      structure: {
        languages: { Python: 24 },
        frameworks: ['Django', 'FastAPI'],
        entry_points: ['manage.py'],
      },
      architecture: {
        api: { file_count: 6 },
        domain: { file_count: 10 },
        data: { file_count: 4 },
        tests: { file_count: 4 },
      },
      circular_dependencies: [],
    });

    renderWithProviders(<ProjectsPage />);

    await waitFor(() => {
      expect(screen.getByText('nex-team/intel-service')).toBeInTheDocument();
    });

    // Open detail modal
    fireEvent.click(screen.getByText('nex-team/intel-service'));

    // Verify INTELLIGENCE tab button exists
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /intelligence/i })).toBeInTheDocument();
    });

    // Switch to INTELLIGENCE tab
    fireEvent.click(screen.getByRole('button', { name: /intelligence/i }));

    await waitFor(() => {
      expect(screen.getByText(/repository intelligence index/i)).toBeInTheDocument();
      expect(screen.getByText('78')).toBeInTheDocument(); // AST symbols
      expect(screen.getByText('52')).toBeInTheDocument(); // Vector chunks
      expect(screen.getByText(/languages & frameworks/i)).toBeInTheDocument();
      expect(screen.getByText(/architecture layers/i)).toBeInTheDocument();
    });
  });

  it('executes hybrid code & symbol search', async () => {
    repositoryApi.getRepoIntelligence.mockResolvedValue({
      status: 'completed',
      stats: { total_files: 10, total_symbols: 20, total_dependencies: 5, total_chunks: 15 },
      structure: { languages: { Python: 10 }, frameworks: [] },
      architecture: {},
      circular_dependencies: [],
    });

    repositoryApi.searchRepoIntelligence.mockResolvedValue({
      results: [
        {
          name: 'BaseWorker',
          symbol_type: 'class',
          file_path: 'apps/worker.py',
          start_line: 12,
          docstring: 'Abstract background worker component.',
          snippet: 'class BaseWorker:\n    def start(self): ...',
        },
      ],
    });

    renderWithProviders(<ProjectsPage />);

    await waitFor(() => {
      expect(screen.getByText('nex-team/intel-service')).toBeInTheDocument();
    });

    fireEvent.click(screen.getByText('nex-team/intel-service'));

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /intelligence/i })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: /intelligence/i }));

    await waitFor(() => {
      expect(screen.getByPlaceholderText(/search functions, classes/i)).toBeInTheDocument();
    });

    const searchInput = screen.getByPlaceholderText(/search functions, classes/i);
    fireEvent.change(searchInput, { target: { value: 'BaseWorker' } });

    const searchBtn = screen.getByRole('button', { name: /^search$/i });
    fireEvent.click(searchBtn);

    await waitFor(() => {
      expect(repositoryApi.searchRepoIntelligence).toHaveBeenCalledWith('repo-intel-1', {
        q: 'BaseWorker',
        mode: 'hybrid',
        type: 'all',
        limit: 15,
      });
      expect(screen.getByText('BaseWorker')).toBeInTheDocument();
      expect(screen.getByText('apps/worker.py:12')).toBeInTheDocument();
    });
  });

  it('normalizes backend overview fields and displays degraded search notice when semantic fails', async () => {
    repositoryApi.getRepoIntelligence.mockResolvedValue({
      repository_id: 'repo-intel-1',
      repository_name: 'intel-service',
      index_status: 'ready',
      index_version: 3,
      total_files: 8,
      total_symbols: 14,
      total_chunks: 18,
      embedded_chunks: 18,
      discovery_summary: { languages: { Python: 8 }, frameworks: ['FastAPI'], entry_points: ['main.py'] },
      architecture_layers: [{ layer_name: 'api', title: 'API', evidence_files: ['main.py'] }],
      circular_dependencies: [],
    });

    repositoryApi.searchRepoIntelligence.mockResolvedValue({
      retrieval_mode: 'hybrid',
      retrieval_mode_used: 'lexical',
      degraded: true,
      degraded_reason: 'Query embedding timed out',
      results: [
        {
          id: 'c1',
          result_type: 'chunk',
          retrieval_source: 'lexical',
          file_path: 'main.py',
          name: 'health_check',
          kind: 'function',
          start_line: 10,
          end_line: 16,
          score: 0.85,
          snippet: 'def health_check(): return {"ok": True}',
        },
      ],
    });

    renderWithProviders(<ProjectsPage />);

    await waitFor(() => {
      expect(screen.getByText('nex-team/intel-service')).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText('nex-team/intel-service'));

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /intelligence/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole('button', { name: /intelligence/i }));

    await waitFor(() => {
      expect(screen.getByText('READY')).toBeInTheDocument();
      expect(screen.getByText('18')).toBeInTheDocument();
    });

    fireEvent.change(screen.getByLabelText(/retrieval mode/i), { target: { value: 'hybrid' } });
    fireEvent.change(screen.getByPlaceholderText(/search functions, classes/i), {
      target: { value: 'health_check' },
    });
    fireEvent.click(screen.getByRole('button', { name: /^search$/i }));

    await waitFor(() => {
      expect(screen.getByText(/semantic vector search degraded/i)).toBeInTheDocument();
      expect(screen.getByText('main.py:10-16')).toBeInTheDocument();
    });
  });

  it('simulates change impact blast radius', async () => {
    repositoryApi.getRepoIntelligence.mockResolvedValue({
      status: 'completed',
      stats: { total_files: 10, total_symbols: 20, total_dependencies: 5, total_chunks: 15 },
      structure: { languages: {}, frameworks: [] },
      architecture: {},
      circular_dependencies: [],
    });

    repositoryApi.analyzeImpact.mockResolvedValue({
      changed_files: ['apps/core/models.py'],
      blast_radius_score: 5,
      affected_files: ['apps/api/views.py', 'apps/core/models.py'],
      affected_tests: ['tests/test_models.py'],
      affected_api_boundaries: ['apps/api/views.py'],
    });

    renderWithProviders(<ProjectsPage />);

    await waitFor(() => {
      expect(screen.getByText('nex-team/intel-service')).toBeInTheDocument();
    });

    fireEvent.click(screen.getByText('nex-team/intel-service'));

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /intelligence/i })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: /intelligence/i }));

    await waitFor(() => {
      expect(screen.getByPlaceholderText(/e\.g\. apps\/backend\/models\.py/i)).toBeInTheDocument();
    });

    const impactInput = screen.getByPlaceholderText(/e\.g\. apps\/backend\/models\.py/i);
    fireEvent.change(impactInput, { target: { value: 'apps/core/models.py' } });

    const impactBtn = screen.getByRole('button', { name: /simulate blast radius/i });
    fireEvent.click(impactBtn);

    await waitFor(() => {
      expect(repositoryApi.analyzeImpact).toHaveBeenCalledWith('repo-intel-1', {
        changed_files: ['apps/core/models.py'],
      });
      expect(screen.getByText(/blast radius summary/i)).toBeInTheDocument();
      expect(screen.getByText(/score: 5/i)).toBeInTheDocument();
      expect(screen.getByText(/1 tests/i)).toBeInTheDocument();
    });
  });
});
