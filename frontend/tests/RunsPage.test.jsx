import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, fireEvent, waitFor } from '@testing-library/react';
import RunsPage from '@/pages/RunsPage';
import { renderWithProviders } from './test-utils';
import { runsApi } from '@/services/runsApi';

const mockNavigate = vi.fn();
vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual('react-router-dom');
  return {
    ...actual,
    useNavigate: () => mockNavigate,
  };
});

vi.mock('@/services/runsApi', () => ({
  runsApi: {
    getRuns: vi.fn(),
    getRun: vi.fn(),
    getRunMetrics: vi.fn(),
    createRun: vi.fn(),
    cancelRun: vi.fn(),
    dispatchRun: vi.fn(),
    getRunEvents: vi.fn().mockResolvedValue({ events: [] }),
    getRunTelemetry: vi.fn().mockResolvedValue({
      total_tokens: 0,
      prompt_tokens: 0,
      completion_tokens: 0,
      models_used: [],
      warnings_count: 0,
      errors_count: 0,
    }),
    createStreamTicket: vi.fn().mockResolvedValue({ ticket: 'mock-ticket-123' }),
    connectRunEventStream: vi.fn().mockResolvedValue({ close: vi.fn() }),
  },
  default: {
    getRuns: vi.fn(),
    getRun: vi.fn(),
    getRunMetrics: vi.fn(),
    createRun: vi.fn(),
    cancelRun: vi.fn(),
    dispatchRun: vi.fn(),
    getRunEvents: vi.fn().mockResolvedValue({ events: [] }),
    getRunTelemetry: vi.fn().mockResolvedValue({
      total_tokens: 0,
      prompt_tokens: 0,
      completion_tokens: 0,
      models_used: [],
      warnings_count: 0,
      errors_count: 0,
    }),
    createStreamTicket: vi.fn().mockResolvedValue({ ticket: 'mock-ticket-123' }),
    connectRunEventStream: vi.fn().mockResolvedValue({ close: vi.fn() }),
  },
}));

describe('RunsPage Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    runsApi.getRuns.mockResolvedValue({
      count: 0,
      results: [],
      ready: false,
    });
    runsApi.getRunMetrics.mockResolvedValue({
      total: 10,
      running: 2,
      completed: 5,
      failed: 2,
      cancelled: 1,
      queued: 0,
    });
    runsApi.getRunEvents.mockResolvedValue({ events: [] });
    runsApi.getRunTelemetry.mockResolvedValue({
      total_tokens: 0,
      prompt_tokens: 0,
      completion_tokens: 0,
      models_used: [],
      warnings_count: 0,
      errors_count: 0,
    });
    runsApi.createStreamTicket.mockResolvedValue({ ticket: 'mock-ticket-123' });
    runsApi.connectRunEventStream.mockResolvedValue({ close: vi.fn() });
  });

  it('renders header, workflow execution guide, and CLI commands', async () => {
    renderWithProviders(<RunsPage />);

    expect(screen.getByText(/AGENT EXECUTION RUNS/i)).toBeInTheDocument();
    expect(screen.getByText(/AUTONOMOUS WORKFLOW EXECUTION VIA CLI/i)).toBeInTheDocument();
    expect(screen.getByText(/TASK EXECUTION/i)).toBeInTheDocument();
    expect(screen.getByText(/CODE REVIEW/i)).toBeInTheDocument();
    expect(screen.getByText(/INSPECTION WORKFLOW/i)).toBeInTheDocument();
    expect(screen.getByText(/nex fix/i)).toBeInTheDocument();
  });

  it('renders real aggregate summary metrics and filters when metric card clicked', async () => {
    renderWithProviders(<RunsPage />);

    await waitFor(() => {
      expect(screen.getByTestId('metric-total')).toHaveTextContent('10');
      expect(screen.getByTestId('metric-running')).toHaveTextContent('2');
      expect(screen.getByTestId('metric-completed')).toHaveTextContent('5');
      expect(screen.getByTestId('metric-failed')).toHaveTextContent('2');
      expect(screen.getByTestId('metric-cancelled')).toHaveTextContent('1');
    });

    // Clicking "RUNNING" card should trigger filter update with status=running
    const runningCard = screen.getByTestId('metric-running');
    fireEvent.click(runningCard);

    await waitFor(() => {
      expect(runsApi.getRuns).toHaveBeenCalledWith(
        expect.objectContaining({ status: 'running' })
      );
    });
  });

  it('renders empty state when no agent runs are recorded', async () => {
    renderWithProviders(<RunsPage />);

    await waitFor(() => {
      expect(screen.getByText(/NO AGENT RUNS RECORDED/i)).toBeInTheDocument();
    });
  });

  it('renders runs table with target scope and repository columns', async () => {
    runsApi.getRuns.mockResolvedValue({
      count: 1,
      results: [
        {
          id: 'run-uuid-12345678',
          command: 'inspect',
          task_description: 'Inspect rate limiter',
          target_path: 'apps/backend/throttling',
          repository_full_name: 'acme/nex-core',
          status: 'completed',
          created_at: '2026-11-03T16:00:00Z',
          duration_seconds: 42.5,
          is_cancellable: false,
          is_terminal: true,
        },
      ],
      ready: true,
    });

    renderWithProviders(<RunsPage />);

    await waitFor(() => {
      expect(screen.getByText('Inspect rate limiter')).toBeInTheDocument();
      expect(screen.getByText('apps/backend/throttling')).toBeInTheDocument();
      expect(screen.getByText('acme/nex-core')).toBeInTheDocument();
      expect(screen.getByText('42.5s')).toBeInTheDocument();
    });
  });

  it('filters runs by search input', async () => {
    runsApi.getRuns.mockResolvedValue({
      count: 2,
      results: [
        {
          id: 'run-alpha-1111',
          command: 'inspect',
          task_description: 'Audit authentication',
          status: 'completed',
          created_at: '2026-11-03T16:00:00Z',
          duration_seconds: 10,
        },
        {
          id: 'run-beta-2222',
          command: 'inspect',
          task_description: 'Audit payments',
          status: 'completed',
          created_at: '2026-11-03T16:00:00Z',
          duration_seconds: 15,
        },
      ],
      ready: true,
    });

    renderWithProviders(<RunsPage />);

    await waitFor(() => {
      expect(screen.getByText('Audit authentication')).toBeInTheDocument();
      expect(screen.getByText('Audit payments')).toBeInTheDocument();
    });

    const searchInput = screen.getByLabelText(/search runs/i);
    fireEvent.change(searchInput, { target: { value: 'authentication' } });

    expect(screen.getByText('Audit authentication')).toBeInTheDocument();
    expect(screen.queryByText('Audit payments')).not.toBeInTheDocument();
  });

  it('opens dispatch modal and creates a new run on submit', async () => {
    runsApi.createRun.mockResolvedValue({
      id: 'new-run-uuid-999',
      command: 'review',
      status: 'queued',
      task_description: 'Review security patch',
      target_path: 'apps/backend/',
      is_cancellable: true,
    });

    renderWithProviders(<RunsPage />);

    const newRunBtn = screen.getByRole('button', { name: /new run/i });
    fireEvent.click(newRunBtn);

    await waitFor(() => {
      expect(screen.getByText(/DISPATCH AGENT RUN/i)).toBeInTheDocument();
    });

    const pathInput = screen.getByPlaceholderText(/apps\/backend/i);
    fireEvent.change(pathInput, { target: { value: 'apps/backend/auth.py' } });

    const descInput = screen.getByPlaceholderText(/Describe the task objective/i);
    fireEvent.change(descInput, { target: { value: 'Review security patch' } });

    const submitBtn = screen.getByRole('button', { name: /dispatch run/i });
    fireEvent.click(submitBtn);

    await waitFor(() => {
      expect(runsApi.createRun).toHaveBeenCalledWith(
        expect.objectContaining({
          command: 'inspect',
          target_path: 'apps/backend/auth.py',
          task_description: 'Review security patch',
        })
      );
    });
  });

  it('cancels run through confirmation modal', async () => {
    runsApi.getRuns.mockResolvedValue({
      count: 1,
      results: [
        {
          id: 'cancel-run-11112222',
          command: 'inspect',
          task_description: 'Active inspection task',
          status: 'running',
          created_at: '2026-11-03T16:00:00Z',
          duration_seconds: null,
          is_cancellable: true,
          is_terminal: false,
        },
      ],
      ready: true,
    });
    runsApi.cancelRun.mockResolvedValue({
      id: 'cancel-run-11112222',
      status: 'cancelled',
      cancelled_at: '2026-11-03T16:05:00Z',
      message: 'Run cancelled successfully.',
    });

    renderWithProviders(<RunsPage />);

    await waitFor(() => {
      expect(screen.getByText('Active inspection task')).toBeInTheDocument();
    });

    const cancelBtn = screen.getByTitle('Cancel Run');
    fireEvent.click(cancelBtn);

    await waitFor(() => {
      expect(screen.getByRole('heading', { name: /cancel agent run/i })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: /yes, cancel run/i })).toBeInTheDocument();
    });

    const confirmBtn = screen.getByRole('button', { name: /yes, cancel run/i });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(runsApi.cancelRun).toHaveBeenCalledWith('cancel-run-11112222');
    });
  });

  it('filters runs by status when select changes', async () => {
    renderWithProviders(<RunsPage />);

    const statusSelect = screen.getByLabelText(/filter runs by status/i);
    fireEvent.change(statusSelect, { target: { value: 'queued' } });

    await waitFor(() => {
      expect(runsApi.getRuns).toHaveBeenCalledWith(
        expect.objectContaining({ status: 'queued' })
      );
    });
  });

  it('navigates to run detail page when details button is clicked', async () => {
    runsApi.getRuns.mockResolvedValue({
      count: 1,
      results: [
        {
          id: 'detail-run-44445555',
          command: 'fix',
          task_description: 'Fix deadlock issue',
          status: 'completed',
          created_at: '2026-11-03T16:00:00Z',
          duration_seconds: 12.3,
          is_cancellable: false,
          is_terminal: true,
        },
      ],
      ready: true,
    });

    renderWithProviders(<RunsPage />);

    await waitFor(() => {
      expect(screen.getByText('Fix deadlock issue')).toBeInTheDocument();
    });

    const detailsBtn = screen.getByRole('button', { name: /details/i });
    fireEvent.click(detailsBtn);

    expect(mockNavigate).toHaveBeenCalledWith('/runs/detail-run-44445555');
  });

  it('renders dispatch button for queued runs and calls runsApi.dispatchRun', async () => {
    runsApi.getRuns.mockResolvedValue({
      count: 1,
      results: [
        {
          id: 'queued-run-1234',
          command: 'inspect',
          task_description: 'Queued inspection',
          status: 'queued',
          created_at: '2026-11-03T16:00:00Z',
          duration_seconds: null,
          is_cancellable: true,
          is_terminal: false,
        },
      ],
      ready: true,
    });
    runsApi.dispatchRun.mockResolvedValue({
      run_id: 'queued-run-1234',
      status: 'accepted',
    });

    renderWithProviders(<RunsPage />);

    await waitFor(() => {
      expect(screen.getByText('Queued inspection')).toBeInTheDocument();
    });

    const dispatchBtn = screen.getByRole('button', { name: /dispatch/i });
    fireEvent.click(dispatchBtn);

    await waitFor(() => {
      expect(runsApi.dispatchRun).toHaveBeenCalledWith('queued-run-1234');
    });
  });

  it('renders error state on API communication failure', async () => {
    runsApi.getRuns.mockRejectedValue(new Error('Network error connecting to backend'));

    renderWithProviders(<RunsPage />);

    await waitFor(() => {
      expect(screen.getByText(/RUNS COMMUNICATION FAILURE/i)).toBeInTheDocument();
      expect(screen.getByText(/Network error connecting to backend/i)).toBeInTheDocument();
    });
  });
});
