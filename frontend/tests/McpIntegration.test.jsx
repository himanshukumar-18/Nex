import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, fireEvent, waitFor } from '@testing-library/react';
import { Routes, Route } from 'react-router-dom';
import ApprovalsPage from '@/pages/ApprovalsPage';
import RunDetailPage from '@/pages/RunDetailPage';
import { renderWithProviders } from './test-utils';
import { repositoryApi } from '@/services/repositoryApi';
import { mcpApi } from '@/services/mcpApi';
import { runsApi } from '@/services/runsApi';

vi.mock('@/services/repositoryApi', () => ({
  repositoryApi: { getOperations: vi.fn() },
}));

vi.mock('@/services/mcpApi', () => ({
  mcpApi: {
    getApprovals: vi.fn(),
    decideApproval: vi.fn(),
    getExecutions: vi.fn(),
  },
}));

vi.mock('@/services/runsApi', () => ({
  runsApi: {
    getRun: vi.fn(),
    cancelRun: vi.fn(),
    approveRun: vi.fn(),
    getRunEvents: vi.fn(),
    getRunTelemetry: vi.fn(),
    createStreamTicket: vi.fn(),
    connectRunEventStream: vi.fn(),
  },
}));

describe('MCP Approval & RunDetail Integration UI', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    repositoryApi.getOperations.mockResolvedValue({ count: 0, results: [] });
    mcpApi.getApprovals.mockResolvedValue({
      approvals: [
        {
          id: 'mcp-appr-1',
          tool_name: 'mcp.github.merge_pr',
          arguments_sanitized: { pr: 42 },
          risk_level: 'sensitive',
          status: 'pending',
          reason: 'Explicit approval required',
        },
      ],
    });
    mcpApi.decideApproval.mockResolvedValue({ id: 'mcp-appr-1', status: 'approved' });
    mcpApi.getExecutions.mockResolvedValue({
      executions: [
        {
          id: 'ex-1',
          tool_name: 'mcp.github.list_issues',
          status: 'succeeded',
          duration_ms: 21.4,
        },
      ],
    });
    runsApi.getRun.mockResolvedValue({
      id: 'run-wait-1',
      command: 'fix',
      status: 'waiting_approval',
      task_description: 'Apply patch and merge PR',
      created_at: '2026-12-05T07:00:00Z',
      is_cancellable: true,
    });
    runsApi.getRunTelemetry.mockResolvedValue({ total_tokens: 0, prompt_tokens: 0, completion_tokens: 0 });
    runsApi.getRunEvents.mockResolvedValue({ events: [], total: 0, latest_sequence: 0 });
  });

  it('ApprovalsPage renders pending MCP approvals and calls decideApproval', async () => {
    renderWithProviders(<ApprovalsPage />);

    await waitFor(() => {
      expect(screen.getByText('mcp.github.merge_pr')).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: /^Approve$/i }));
    await waitFor(() => {
      expect(mcpApi.decideApproval).toHaveBeenCalledWith('mcp-appr-1', expect.objectContaining({ approved: true }));
    });
  });

  it('RunDetailPage renders Approve & Resume banner for waiting_approval run with MCP tab', async () => {
    renderWithProviders(
      <Routes>
        <Route path="/runs/:runId" element={<RunDetailPage />} />
      </Routes>,
      { initialEntries: ['/runs/run-wait-1'] }
    );

    await waitFor(() => {
      expect(screen.getByTestId('run-approval-banner')).toBeInTheDocument();
      expect(screen.getByText(/MCP TOOL APPROVAL REQUIRED: mcp.github.merge_pr/i)).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId('approve-resume-btn'));
    await waitFor(() => {
      expect(mcpApi.decideApproval).toHaveBeenCalledWith('mcp-appr-1', expect.objectContaining({ approved: true }));
    });
  });
});
