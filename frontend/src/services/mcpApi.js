import api from './api';

/**
 * NEX MCP Tool System API Service (Step 16).
 * All communication goes strictly through authenticated Django `/api/v1/mcp/*` endpoints.
 * Raw credentials/tokens are never returned by or cached in the browser.
 */
export const mcpApi = {
  async getServers(params = {}) {
    const response = await api.get('/mcp/servers/', { params });
    return response.data;
  },

  async getServer(id) {
    const response = await api.get(`/mcp/servers/${id}/`);
    return response.data;
  },

  async createServer(payload) {
    const response = await api.post('/mcp/servers/', payload);
    return response.data;
  },

  async updateServer(id, payload) {
    const response = await api.patch(`/mcp/servers/${id}/`, payload);
    return response.data;
  },

  async deleteServer(id) {
    const response = await api.delete(`/mcp/servers/${id}/`);
    return response.data;
  },

  async connectServer(id) {
    const response = await api.post(`/mcp/servers/${id}/connect/`);
    return response.data;
  },

  async disconnectServer(id) {
    const response = await api.post(`/mcp/servers/${id}/disconnect/`);
    return response.data;
  },

  async refreshServer(id) {
    const response = await api.post(`/mcp/servers/${id}/refresh/`);
    return response.data;
  },

  async testServer(id) {
    const response = await api.post(`/mcp/servers/${id}/test/`);
    return response.data;
  },

  async getServerHealth(id) {
    const response = await api.get(`/mcp/servers/${id}/health/`);
    return response.data;
  },

  async getTools(params = {}) {
    const response = await api.get('/mcp/tools/', { params });
    return response.data;
  },

  async updateTool(id, payload) {
    const response = await api.patch(`/mcp/tools/${id}/`, payload);
    return response.data;
  },

  async getPermissions(params = {}) {
    const response = await api.get('/mcp/permissions/', { params });
    return response.data;
  },

  async createPermission(payload) {
    const response = await api.post('/mcp/permissions/', payload);
    return response.data;
  },

  async deletePermission(id) {
    const response = await api.delete(`/mcp/permissions/${id}/`);
    return response.data;
  },

  async getApprovals(params = {}) {
    const response = await api.get('/mcp/approvals/', { params });
    return response.data;
  },

  async decideApproval(id, { approved, reason = '' }) {
    const response = await api.post(`/mcp/approvals/${id}/decide/`, { approved, reason });
    return response.data;
  },

  async getExecutions(params = {}) {
    const response = await api.get('/mcp/executions/', { params });
    return response.data;
  },
};

export default mcpApi;
