import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import { Routes, Route } from 'react-router-dom';
import RunDetailPage from '@/pages/RunDetailPage';
import { renderWithProviders } from './test-utils';
import { runsApi } from '@/services/runsApi';
import { sandboxApi } from '@/services/sandboxApi';

vi.mock('@/services/runsApi', () => ({
  runsApi: {
    getRun: vi.fn(),
    cancelRun: vi.fn(),
    getRunEvents: vi.fn(),
    getRunTelemetry: vi.fn(),
    createStreamTicket: vi.fn(),
    connectRunEventStream: vi.fn(),
  },
  default: {
    getRun: vi.fn(),
    cancelRun: vi.fn(),
    getRunEvents: vi.fn(),
    getRunTelemetry: vi.fn(),
    createStreamTicket: vi.fn(),
    connectRunEventStream: vi.fn(),
  },
}));

vi.mock('@/services/sandboxApi', () => ({
  sandboxApi: {
    getRunSandboxExecutions: vi.fn(),
  },
}));

describe('RunDetailPage Component', () => {
  const mockCompletedRun = {
    id: 'run-12345678-abcd-0000-0000-000000000000',
    command: 'inspect',
    status: 'completed',
    task_description: 'Full repository architecture inspection',
    target_path: 'apps/backend',
    source: 'web',
    commit_sha: 'commit123456',
    duration_seconds: 45.2,
    is_cancellable: false,
    created_at: '2026-11-21T10:00:00Z',
    started_at: '2026-11-21T10:00:05Z',
    completed_at: '2026-11-21T10:00:50Z',
    result: {
      schema_version: '1.0.0',
      summary: 'Well modularized Django application.',
      architecture_type: 'modular_monolith',
      technologies: [{ name: 'Python', category: 'language', version: '3.12' }],
    },
    error: null,
  };

  const mockRunningRun = {
    id: 'run-87654321-abcd-0000-0000-000000000000',
    command: 'inspect',
    status: 'running',
    task_description: 'Active inspection run',
    target_path: '',
    source: 'cli',
    duration_seconds: null,
    is_cancellable: true,
    created_at: '2026-11-21T10:10:00Z',
    started_at: '2026-11-21T10:10:02Z',
    completed_at: null,
    result: null,
    error: null,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    runsApi.getRunTelemetry.mockResolvedValue({
      total_tokens: 1200,
      prompt_tokens: 1000,
      completion_tokens: 200,
      total_duration_ms: 5000,
      models_used: ['gemini-2.0-flash'],
      warnings_count: 0,
      errors_count: 0,
      completed_nodes_count: 1,
      failed_nodes_count: 0,
      active_stage: 'discovery',
      active_node: 'discover_files',
      stages: [
        { stage: 'discovery', node: 'discover_files', duration_ms: 2500 },
        { stage: 'synthesis', node: 'synthesize_report', duration_ms: 2500 },
      ],
    });
    runsApi.getRunEvents.mockResolvedValue({
      run_id: 'run-12345678-abcd-0000-0000-000000000000',
      total: 0,
      latest_sequence: 0,
      events: [],
    });
    runsApi.createStreamTicket.mockResolvedValue({ ticket: 'stream-ticket-mock' });
    runsApi.connectRunEventStream.mockResolvedValue({ close: vi.fn() });
    sandboxApi.getRunSandboxExecutions.mockResolvedValue({ executions: [] });
  });

  const renderComponent = (runId = 'run-12345678-abcd-0000-0000-000000000000') => {
    return renderWithProviders(
      <Routes>
        <Route path="/runs/:runId" element={<RunDetailPage />} />
      </Routes>,
      { initialEntries: [`/runs/${runId}`] }
    );
  };

  it('renders loading skeleton while fetching run', () => {
    runsApi.getRun.mockImplementation(() => new Promise(() => {}));
    renderComponent();
    expect(screen.getByTestId('run-detail-loading')).toBeInTheDocument();
  });

  it('renders error state when run is not found', async () => {
    runsApi.getRun.mockResolvedValue(null);
    renderComponent('nonexistent-run');

    await waitFor(() => {
      expect(screen.getByTestId('run-detail-error')).toBeInTheDocument();
      expect(screen.getByText(/Run not found/i)).toBeInTheDocument();
    });
  });

  it('renders run details, metadata grid, and report tab for completed run', async () => {
    runsApi.getRun.mockResolvedValue(mockCompletedRun);
    renderComponent(mockCompletedRun.id);

    await waitFor(() => {
      expect(screen.getByTestId('run-detail-page')).toBeInTheDocument();
    });

    expect(screen.getByText('RUN RUN-1234')).toBeInTheDocument();
    expect(screen.getByText('COMPLETED')).toBeInTheDocument();
    expect(screen.getByText('INSPECT')).toBeInTheDocument();
    expect(screen.getByText('Full repository architecture inspection')).toBeInTheDocument();
    expect(screen.getByText('45.2s')).toBeInTheDocument();
    expect(screen.getByText('apps/backend')).toBeInTheDocument();
    expect(screen.getByText('TERMINAL')).toBeInTheDocument();

    // Inspection report viewer is rendered in default report tab
    expect(screen.getByTestId('inspection-report-viewer')).toBeInTheDocument();
    expect(screen.getByText('Well modularized Django application.')).toBeInTheDocument();

    // Not cancellable, cancel button shouldn't exist
    expect(screen.queryByTestId('cancel-run-btn')).not.toBeInTheDocument();
  });

  it('switches between tabs: Execution Timeline and Telemetry & Usage', async () => {
    runsApi.getRun.mockResolvedValue(mockCompletedRun);
    renderComponent(mockCompletedRun.id);

    await waitFor(() => {
      expect(screen.getByTestId('run-detail-page')).toBeInTheDocument();
    });

    // Switch to Telemetry tab
    const telemetryTab = screen.getByRole('tab', { name: /Telemetry & Usage/i });
    fireEvent.click(telemetryTab);

    await waitFor(() => {
      expect(screen.getByTestId('tab-content-telemetry')).toBeInTheDocument();
    });

    expect(screen.getByText('1,200')).toBeInTheDocument(); // total tokens
    expect(screen.getByText('1,000')).toBeInTheDocument(); // prompt tokens
    expect(screen.getByText('200')).toBeInTheDocument();   // completion tokens
    expect(screen.getByText('gemini-2.0-flash')).toBeInTheDocument();
    expect(screen.getByText(/Monetary Cost Policy/i)).toBeInTheDocument();

    // Switch to Execution tab
    const executionTab = screen.getByRole('tab', { name: /Execution Timeline/i });
    fireEvent.click(executionTab);

    await waitFor(() => {
      expect(screen.getByTestId('tab-content-execution')).toBeInTheDocument();
    });
  });

  it('shows cancel button and confirms cancellation for cancellable run', async () => {
    runsApi.getRun.mockResolvedValue(mockRunningRun);
    runsApi.cancelRun.mockResolvedValue({ status: 'cancellation_requested' });

    renderComponent(mockRunningRun.id);

    await waitFor(() => {
      expect(screen.getByTestId('run-detail-page')).toBeInTheDocument();
    });

    // Check for Live SSE badge
    expect(screen.getByText('LIVE SSE')).toBeInTheDocument();

    const cancelBtn = screen.getByTestId('cancel-run-btn');
    expect(cancelBtn).toBeInTheDocument();

    fireEvent.click(cancelBtn);

    // Confirm dialog appears
    expect(screen.getByText('CANCEL AGENT RUN?')).toBeInTheDocument();
    const confirmCancelBtn = screen.getByRole('button', { name: /YES, CANCEL RUN/i });

    fireEvent.click(confirmCancelBtn);

    await waitFor(() => {
      expect(runsApi.cancelRun).toHaveBeenCalledWith(mockRunningRun.id);
    });
  });

  it('renders failure diagnostics tab when run has error', async () => {
    runsApi.getRun.mockResolvedValue({
      ...mockCompletedRun,
      status: 'failed',
      result: null,
      error: { code: 'EXECUTION_FAILED', message: 'Syntax analysis crashed' },
    });

    renderComponent(mockCompletedRun.id);

    await waitFor(() => {
      expect(screen.getByTestId('tab-content-diagnostics')).toBeInTheDocument();
      expect(screen.getByText('AGENT RUN FAILURE DIAGNOSTICS')).toBeInTheDocument();
      expect(screen.getByText('EXECUTION_FAILED')).toBeInTheDocument();
      expect(screen.getByText(/Syntax analysis crashed/i)).toBeInTheDocument();
      expect(screen.getByText('Recommended Troubleshooting Actions')).toBeInTheDocument();
    });
  });

  it('renders structured sandbox test counts, expandable failures, and missing report status', async () => {
    runsApi.getRun.mockResolvedValue({
      ...mockCompletedRun,
      command: 'test',
      status: 'completed',
      result: { report_type: 'sandbox_test_report' },
    });
    sandboxApi.getRunSandboxExecutions.mockResolvedValue({
      executions: [
        {
          execution_id: 'exec-ui-1',
          runtime_profile: 'python',
          command_profile: 'pytest',
          status: 'failed',
          cleanup_status: 'cleaned',
          exit_code: 1,
          duration_ms: 350,
          workspace_mode: 'read_only',
          stdout_excerpt: '1 failed, 2 passed, 1 skipped',
          test_report: {
            report_status: 'parsed',
            report_format: 'junit_xml',
            framework: 'pytest',
            total_tests: 4,
            passed_tests: 2,
            failed_tests: 1,
            skipped_tests: 1,
            error_count: 0,
            duration_seconds: 0.35,
            truncated: true,
            failures: [
              {
                test_name: 'test_login_guard',
                test_file: 'tests/test_auth.py:21',
                error_type: 'AssertionError',
                message: 'expected 403 got 200',
                traceback: 'tests/test_auth.py:21: in test_login_guard\n    assert resp.status == 403',
              },
            ],
          },
        },
        {
          execution_id: 'exec-ui-2',
          runtime_profile: 'node',
          command_profile: 'vitest',
          status: 'failed',
          cleanup_status: 'cleaned',
          exit_code: 2,
          workspace_mode: 'read_only',
          test_report: {
            report_status: 'missing',
            report_format: 'junit_xml',
            framework: 'vitest',
          },
        },
      ],
    });

    renderComponent(mockCompletedRun.id);

    await waitFor(() => {
      expect(screen.getByTestId('tab-content-sandbox')).toBeInTheDocument();
    });

    expect(screen.getByText('REPORT: PARSED')).toBeInTheDocument();
    expect(screen.getByText('REPORT TRUNCATED')).toBeInTheDocument();
    expect(screen.getByText('test_login_guard')).toBeInTheDocument();
    expect(screen.getByText('tests/test_auth.py:21')).toBeInTheDocument();
    expect(screen.getByText('expected 403 got 200')).toBeInTheDocument();
    expect(screen.getByText(/Structured test report unavailable \(missing\)/i)).toBeInTheDocument();

    // Traceback hidden until expanded
    expect(screen.queryByText(/assert resp\.status == 403/i)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Show Details/i }));
    expect(screen.getByText(/assert resp\.status == 403/i)).toBeInTheDocument();
  });
});
