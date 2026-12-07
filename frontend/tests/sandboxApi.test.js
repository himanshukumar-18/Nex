import { describe, it, expect, vi, beforeEach } from 'vitest';
import api from '@/services/api';
import { sandboxApi } from '@/services/sandboxApi';

vi.mock('@/services/api', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
}));

describe('sandboxApi service', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('calls Django /sandbox/* and /agent-runs/:id/sandbox/ endpoints', async () => {
    api.get.mockResolvedValue({ data: { executions: [] } });
    await sandboxApi.getExecutions({ agent_run_id: 'run-1' });
    expect(api.get).toHaveBeenCalledWith('/sandbox/executions/', {
      params: { agent_run_id: 'run-1' },
    });

    await sandboxApi.getRunSandboxExecutions('run-1');
    expect(api.get).toHaveBeenCalledWith('/agent-runs/run-1/sandbox/');

    api.get.mockResolvedValue({ data: { execution_id: 'sbx-1' } });
    await sandboxApi.getExecution('sbx-1');
    expect(api.get).toHaveBeenCalledWith('/sandbox/executions/sbx-1/');

    api.post.mockResolvedValue({ data: { execution_id: 'sbx-1', status: 'cancelling' } });
    await sandboxApi.cancelExecution('sbx-1');
    expect(api.post).toHaveBeenCalledWith('/sandbox/executions/sbx-1/cancel/');
  });
});
