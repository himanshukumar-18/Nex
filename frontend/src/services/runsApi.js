/**
 * NEX Frontend — Agent Runs API Service.
 *
 * Pre-configured service boundary communicating with Django backend for
 * autonomous agent execution workflows. Handles unmounted backend endpoints
 * gracefully (404/not implemented) during transitional development phases.
 */

import api from './api';

/**
 * Fetch paginated agent execution runs.
 *
 * @param {Object|string} [params] Query parameters object or cursor URL string
 * @param {string} [params.status] 'queued' | 'running' | 'waiting_approval' | 'completed' | 'failed' | 'cancelled'
 * @param {string} [params.command] 'inspect' | 'review' | 'fix' | 'test' | 'security'
 * @param {string} [params.cursor]
 * @returns {Promise<{ count: number, results: Array, next: string|null, previous: string|null, ready: boolean }>}
 */
export async function getRuns(params = {}) {
  try {
    let url = '/agent-runs/';
    let requestParams = typeof params === 'object' ? { ...params } : {};

    if (typeof params === 'string') {
      url = params;
      requestParams = {};
    }

    const response = await api.get(url, { params: requestParams });
    const data = response.data || {};
    const results = Array.isArray(data.results) ? data.results : Array.isArray(data) ? data : [];
    return {
      count: data.count ?? results.length,
      results,
      next: data.next || null,
      previous: data.previous || null,
      ready: true,
    };
  } catch (error) {
    // If backend endpoint is not yet mounted (404 / 501 / 405), return clean readiness state
    if (error?.status === 404 || error?.status === 501 || error?.status === 405) {
      return {
        count: 0,
        results: [],
        next: null,
        previous: null,
        ready: false,
      };
    }
    throw error;
  }
}

/**
 * Fetch detail for a single agent execution run, including its event timeline.
 *
 * @param {string} id - Agent Run UUID
 * @returns {Promise<Object|null>}
 */
export async function getRun(id) {
  try {
    const response = await api.get(`/agent-runs/${id}/`);
    return response.data;
  } catch (error) {
    if (error?.status === 404 || error?.status === 501) {
      return null;
    }
    throw error;
  }
}

/**
 * Create a new agent run (queued state in Phase 1).
 *
 * @param {Object} payload
 * @param {string} payload.command - 'inspect' | 'review' | 'fix' | 'test' | 'security'
 * @param {string} [payload.repository_id] - UUID of the target repository
 * @param {string} [payload.task_description] - Optional task prompt
 * @param {string} [payload.target_path] - Safe target path (relative)
 * @param {Object} [payload.config] - Optional JSON config dictionary
 * @returns {Promise<Object>}
 */
export async function createRun(payload) {
  const response = await api.post('/agent-runs/', payload);
  return response.data;
}

/**
 * Request cancellation of a queued or running agent run.
 *
 * @param {string} id - Agent Run UUID
 * @returns {Promise<Object>}
 */
export async function cancelRun(id) {
  const response = await api.post(`/agent-runs/${id}/cancel/`);
  return response.data;
}

/**
 * Submit a human approval or rejection decision for a paused agent run.
 *
 * @param {string} id - Agent Run UUID
 * @param {Object} payload
 * @param {boolean} payload.approved
 * @param {string} [payload.reason]
 * @returns {Promise<Object>}
 */
export async function approveRun(id, { approved, reason = '' }) {
  const response = await api.post(`/agent-runs/${id}/approve/`, { approved, reason });
  return response.data;
}

export async function getRunReview(id) {
  const response = await api.get(`/agent-runs/${id}/review/`);
  return response.data;
}

export async function submitRunReview(id, payload) {
  const response = await api.post(`/agent-runs/${id}/review/`, payload);
  return response.data;
}

export async function getRunDelivery(id) {
  const response = await api.get(`/agent-runs/${id}/delivery/`);
  return response.data;
}

export async function submitRunDelivery(id, payload) {
  const response = await api.post(`/agent-runs/${id}/delivery/`, payload);
  return response.data;
}

/**
 * Dispatch a queued agent run to the execution runtime.
 *
 * @param {string} id - Agent Run UUID
 * @returns {Promise<Object>}
 */
export async function dispatchRun(id) {
  const response = await api.post(`/agent-runs/${id}/dispatch/`);
  return response.data;
}

/**
 * Fetch historical execution events for an agent run.
 *
 * @param {string} id - Agent Run UUID
 * @param {Object} [params]
 * @param {number} [params.after_sequence]
 * @param {number} [params.limit]
 * @param {string} [params.stage]
 * @param {string} [params.event_type]
 * @returns {Promise<{ run_id: string, total: number, latest_sequence: number, events: Array }>}
 */
export async function getRunEvents(id, params = {}) {
  const response = await api.get(`/agent-runs/${id}/events/`, { params });
  return response.data;
}

/**
 * Fetch aggregated telemetry metrics for an agent run.
 *
 * @param {string} id - Agent Run UUID
 * @returns {Promise<Object>}
 */
export async function getRunTelemetry(id) {
  const response = await api.get(`/agent-runs/${id}/telemetry/`);
  return response.data;
}

/**
 * Request a single-use stream ticket for browser EventSource SSE connection.
 *
 * @param {string} id - Agent Run UUID
 * @returns {Promise<{ ticket: string, expires_in: number, run_id: string }>}
 */
export async function createStreamTicket(id) {
  const response = await api.post(`/agent-runs/${id}/events/ticket/`);
  return response.data;
}

/**
 * Connect to real-time SSE event stream for an agent run using single-use ticket.
 *
 * @param {string} id - Agent Run UUID
 * @param {Object} callbacks
 * @param {Function} [callbacks.onEvent] - Called on each event: (eventObj, eventType) => void
 * @param {Function} [callbacks.onError] - Called on stream error: (error) => void
 * @param {Function} [callbacks.onClose] - Called on terminal stream closure: (closeData) => void
 * @param {number} [callbacks.afterSequence=0] - Replay starting sequence
 * @returns {Promise<{ close: () => void }>} Active stream controller
 */
export async function connectRunEventStream(id, { onEvent, onError, onClose, afterSequence = 0 } = {}) {
  const ticketData = await createStreamTicket(id);
  const baseURL = api.defaults.baseURL || '/api/v1';
  let streamUrl = `${baseURL}/agent-runs/${id}/events/stream/?ticket=${encodeURIComponent(ticketData.ticket)}`;
  if (afterSequence > 0) {
    streamUrl += `&after_sequence=${afterSequence}`;
  }

  const eventSource = new EventSource(streamUrl);

  const eventTypes = [
    'run.started',
    'run.completed',
    'run.failed',
    'run.cancelled',
    'run.waiting_approval',
    'workflow.started',
    'workflow.completed',
    'workflow.stage.started',
    'workflow.stage.completed',
    'workflow.stage.failed',
    'workflow.node.started',
    'workflow.node.completed',
    'workflow.node.failed',
    'llm.request.started',
    'llm.request.completed',
    'llm.usage',
    'tool.started',
    'tool.completed',
    'tool.failed',
    'mcp.discovery.completed',
    'mcp.policy.denied',
    'mcp.approval.requested',
    'mcp.approval.resolved',
    'sandbox.queued',
    'sandbox.creating',
    'sandbox.started',
    'sandbox.completed',
    'sandbox.failed',
    'sandbox.timed_out',
    'sandbox.cancelled',
    'sandbox.cleaned',
    'sandbox.cleanup_failed',
    'sandbox.denied',
    'execution.progress',
    'execution.warning',
    'execution.log',
    'run.cancellation.requested',
    'run.cancellation.acknowledged',
  ];

  eventTypes.forEach((eventType) => {
    eventSource.addEventListener(eventType, (e) => {
      try {
        const parsed = JSON.parse(e.data);
        if (onEvent) onEvent(parsed, eventType);
      } catch (err) {
        console.error('Failed to parse SSE event data:', err);
      }
    });
  });

  eventSource.addEventListener('close', (e) => {
    try {
      const data = JSON.parse(e.data);
      if (onClose) onClose(data);
    } catch {
      if (onClose) onClose({ reason: 'closed' });
    }
    eventSource.close();
  });

  eventSource.onerror = (err) => {
    if (onError) onError(err);
  };

  return {
    close: () => {
      eventSource.close();
    },
    raw: eventSource,
  };
}

/**
 * Fetch aggregated status metrics for the user's agent runs.
 *
 * @returns {Promise<{ total: number, running: number, completed: number, failed: number, cancelled: number, queued: number, waiting_approval: number }>}
 */
export async function getRunMetrics() {
  const response = await api.get('/agent-runs/metrics/');
  return response.data;
}

export const runsApi = {
  getRuns,
  getRun,
  getRunMetrics,
  createRun,
  cancelRun,
  approveRun,
  getRunReview,
  submitRunReview,
  getRunDelivery,
  submitRunDelivery,
  dispatchRun,
  getRunEvents,
  getRunTelemetry,
  createStreamTicket,
  connectRunEventStream,
};

export default runsApi;
