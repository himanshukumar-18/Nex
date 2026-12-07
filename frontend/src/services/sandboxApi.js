import api from './api';

/**
 * NEX Code Sandbox API Service (Step 17).
 * Communicates strictly through authenticated Django `/api/v1/sandbox/*` and
 * `/api/v1/agent-runs/:id/sandbox/` endpoints. Never touches FastAPI or Docker.
 */
export const sandboxApi = {
  async getExecutions(params = {}) {
    const response = await api.get('/sandbox/executions/', { params });
    return response.data;
  },

  async getRunSandboxExecutions(runId) {
    try {
      const response = await api.get(`/agent-runs/${runId}/sandbox/`);
      return response.data;
    } catch (error) {
      if (error?.status === 404 || error?.status === 501) {
        return { run_id: runId, executions: [] };
      }
      throw error;
    }
  },

  async getExecution(executionId) {
    const response = await api.get(`/sandbox/executions/${executionId}/`);
    return response.data;
  },

  async cancelExecution(executionId) {
    const response = await api.post(`/sandbox/executions/${executionId}/cancel/`);
    return response.data;
  },
};

export default sandboxApi;
