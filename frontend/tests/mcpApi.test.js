import { describe, it, expect, vi, beforeEach } from 'vitest';
import api from '@/services/api';
import { mcpApi } from '@/services/mcpApi';

vi.mock('@/services/api', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
}));

describe('mcpApi service', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('calls Django /mcp/* endpoints correctly', async () => {
    api.get.mockResolvedValue({ data: { servers: [] } });
    await mcpApi.getServers({ transport: 'streamable_http' });
    expect(api.get).toHaveBeenCalledWith('/mcp/servers/', { params: { transport: 'streamable_http' } });

    api.post.mockResolvedValue({ data: { id: 'srv-1' } });
    await mcpApi.createServer({ name: 'Docs', slug: 'docs' });
    expect(api.post).toHaveBeenCalledWith('/mcp/servers/', { name: 'Docs', slug: 'docs' });

    await mcpApi.connectServer('srv-1');
    expect(api.post).toHaveBeenCalledWith('/mcp/servers/srv-1/connect/');

    await mcpApi.testServer('srv-1');
    expect(api.post).toHaveBeenCalledWith('/mcp/servers/srv-1/test/');

    api.patch.mockResolvedValue({ data: { is_enabled: false } });
    await mcpApi.updateTool('tool-1', { is_enabled: false });
    expect(api.patch).toHaveBeenCalledWith('/mcp/tools/tool-1/', { is_enabled: false });

    api.post.mockResolvedValue({ data: { status: 'approved' } });
    await mcpApi.decideApproval('appr-1', { approved: true, reason: 'LGTM' });
    expect(api.post).toHaveBeenCalledWith('/mcp/approvals/appr-1/decide/', {
      approved: true,
      reason: 'LGTM',
    });

    api.delete.mockResolvedValue({ data: {} });
    await mcpApi.deletePermission('perm-1');
    expect(api.delete).toHaveBeenCalledWith('/mcp/permissions/perm-1/');
  });
});
