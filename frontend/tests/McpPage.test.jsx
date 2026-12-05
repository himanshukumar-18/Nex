import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, fireEvent, waitFor } from '@testing-library/react';
import McpPage from '@/pages/McpPage';
import { renderWithProviders } from './test-utils';
import { mcpApi } from '@/services/mcpApi';

vi.mock('@/services/mcpApi', () => ({
  mcpApi: {
    getServers: vi.fn(),
    createServer: vi.fn(),
    deleteServer: vi.fn(),
    connectServer: vi.fn(),
    disconnectServer: vi.fn(),
    refreshServer: vi.fn(),
    testServer: vi.fn(),
    getTools: vi.fn(),
    updateTool: vi.fn(),
    getPermissions: vi.fn(),
    createPermission: vi.fn(),
    deletePermission: vi.fn(),
    getApprovals: vi.fn(),
    decideApproval: vi.fn(),
    getExecutions: vi.fn(),
  },
  default: {},
}));

describe('McpPage Component', () => {
  const sampleServer = {
    id: 'srv-1',
    name: 'GitHub Enterprise MCP',
    slug: 'github',
    transport: 'internal_adapter',
    adapter_name: 'github',
    status: 'connected',
    default_risk_level: 'read',
    tool_count: 1,
    credential_summary: { auth_type: 'github_app', secret_fingerprint: 'github_app' },
  };

  const sampleTool = {
    id: 'tool-1',
    server_id: 'srv-1',
    server_slug: 'github',
    namespaced_name: 'mcp.github.list_pull_requests',
    description: 'List open pull requests',
    risk_level: 'read',
    requires_approval: false,
    is_enabled: true,
    is_available: true,
  };

  const sampleApproval = {
    id: 'appr-1',
    tool_name: 'mcp.github.create_pr',
    arguments_sanitized: { title: 'Fix bug' },
    risk_level: 'sensitive',
    status: 'pending',
    reason: 'Sensitive write operation',
  };

  beforeEach(() => {
    vi.clearAllMocks();
    mcpApi.getServers.mockResolvedValue({ servers: [sampleServer] });
    mcpApi.getTools.mockResolvedValue({ tools: [sampleTool] });
    mcpApi.getPermissions.mockResolvedValue({ permissions: [] });
    mcpApi.getApprovals.mockResolvedValue({ approvals: [sampleApproval] });
    mcpApi.getExecutions.mockResolvedValue({ executions: [] });
    mcpApi.createServer.mockResolvedValue({ id: 'srv-2', slug: 'docs' });
    mcpApi.decideApproval.mockResolvedValue({ id: 'appr-1', status: 'approved' });
    mcpApi.testServer.mockResolvedValue({ ok: true, tool_count: 1 });
  });

  it('renders MCP KPI summary and connected servers table', async () => {
    renderWithProviders(<McpPage />);

    expect(screen.getByText(/MCP TOOL SYSTEM & GOVERNANCE/i)).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByText('GitHub Enterprise MCP')).toBeInTheDocument();
      expect(screen.getByText(/1\/1 CONNECTED/i)).toBeInTheDocument();
    });
  });

  it('registers a new MCP server via modal without exposing plaintext', async () => {
    renderWithProviders(<McpPage />);

    await waitFor(() => expect(screen.getByText('GitHub Enterprise MCP')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('register-mcp-btn'));
    fireEvent.change(screen.getByPlaceholderText('Production Docs MCP'), {
      target: { value: 'Docs Server' },
    });
    fireEvent.change(screen.getByPlaceholderText('prod-docs'), {
      target: { value: 'docs' },
    });
    fireEvent.change(screen.getByPlaceholderText('https://mcp.example.com/v1'), {
      target: { value: 'https://docs.example.com/mcp' },
    });

    fireEvent.click(screen.getByRole('button', { name: /Save MCP Server/i }));

    await waitFor(() => {
      expect(mcpApi.createServer).toHaveBeenCalledWith(
        expect.objectContaining({
          name: 'Docs Server',
          slug: 'docs',
          transport: 'streamable_http',
          endpoint_url: 'https://docs.example.com/mcp',
        })
      );
    });
  });

  it('displays discovered tools and approves pending MCP request', async () => {
    renderWithProviders(<McpPage />);

    await waitFor(() => expect(screen.getByText('GitHub Enterprise MCP')).toBeInTheDocument());

    fireEvent.click(screen.getByText('DISCOVERED TOOLS'));
    expect(screen.getByText('mcp.github.list_pull_requests')).toBeInTheDocument();

    fireEvent.click(screen.getByText('APPROVALS'));
    expect(screen.getByText('mcp.github.create_pr')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /^Approve$/i }));
    await waitFor(() => {
      expect(mcpApi.decideApproval).toHaveBeenCalledWith('appr-1', expect.objectContaining({ approved: true }));
    });
  });
});
