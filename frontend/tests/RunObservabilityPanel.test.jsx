import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import RunObservabilityPanel, { INSPECT_STAGES } from '@/components/runs/RunObservabilityPanel';
import { runsApi } from '@/services/runsApi';

vi.mock('@/services/runsApi', () => ({
  runsApi: {
    getRunTelemetry: vi.fn(),
    getRunEvents: vi.fn(),
    createStreamTicket: vi.fn(),
    connectRunEventStream: vi.fn(),
  },
  default: {
    getRunTelemetry: vi.fn(),
    getRunEvents: vi.fn(),
    createStreamTicket: vi.fn(),
    connectRunEventStream: vi.fn(),
  },
}));

describe('RunObservabilityPanel Component', () => {
  let mockStreamClose;
  let capturedCallbacks;

  beforeEach(() => {
    vi.clearAllMocks();
    mockStreamClose = vi.fn();
    capturedCallbacks = {};

    runsApi.getRunTelemetry.mockResolvedValue({
      total_tokens: 1540,
      prompt_tokens: 1200,
      completion_tokens: 340,
      total_duration_ms: 12400,
      models_used: ['gemini-1.5-pro'],
      warnings_count: 1,
      errors_count: 0,
      completed_nodes_count: 2,
      failed_nodes_count: 0,
      active_stage: 'context_collection',
      active_node: 'collect_context',
    });

    runsApi.getRunEvents.mockResolvedValue({
      run_id: 'test-run-123',
      total: 2,
      latest_sequence: 2,
      events: [
        {
          id: 'evt-1',
          sequence: 1,
          event_type: 'workflow.node.started',
          stage: 'discovery',
          node: 'discover_repository',
          severity: 'INFO',
          message: 'Starting repository discovery',
          data: {},
          created_at: '2026-11-19T10:00:00Z',
        },
        {
          id: 'evt-2',
          sequence: 2,
          event_type: 'workflow.node.completed',
          stage: 'discovery',
          node: 'discover_repository',
          severity: 'INFO',
          message: 'Repository discovery complete',
          data: { duration_ms: 1500 },
          created_at: '2026-11-19T10:00:01Z',
        },
      ],
    });

    runsApi.createStreamTicket.mockResolvedValue({ ticket: 'stream-ticket-abc' });
    runsApi.connectRunEventStream.mockImplementation(async (id, callbacks) => {
      capturedCallbacks = callbacks;
      return { close: mockStreamClose };
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('renders telemetry metrics and 12-stage stepper for inspect workflow', async () => {
    const run = {
      id: 'test-run-123',
      command: 'inspect',
      status: 'running',
      started_at: '2026-11-19T10:00:00Z',
    };

    render(<RunObservabilityPanel run={run} />);

    // Verify Telemetry header
    expect(screen.getByText(/LIVE EXECUTION OBSERVABILITY/i)).toBeInTheDocument();

    // Verify 12 stages exist in the DOM
    INSPECT_STAGES.forEach((stage) => {
      expect(screen.getByText(stage.label)).toBeInTheDocument();
    });

    // Verify token counts from initial telemetry
    await waitFor(() => {
      expect(screen.getByText('1,540')).toBeInTheDocument();
      expect(screen.getByText(/gemini-1.5-pro/i)).toBeInTheDocument();
      expect(screen.getByText(/1 Warn/i)).toBeInTheDocument();
    });
  });

  it('connects to SSE stream for running runs and receives live events', async () => {
    const run = {
      id: 'test-run-123',
      command: 'inspect',
      status: 'running',
      started_at: '2026-11-19T10:00:00Z',
    };

    render(<RunObservabilityPanel run={run} />);

    await waitFor(() => {
      expect(runsApi.connectRunEventStream).toHaveBeenCalledWith(
        'test-run-123',
        expect.any(Object)
      );
    });

    // Simulate incoming SSE event
    act(() => {
      if (capturedCallbacks.onEvent) {
        capturedCallbacks.onEvent(
          {
            sequence: 3,
            event_type: 'workflow.node.started',
            stage: 'technology_detection',
            node: 'detect_technologies',
            severity: 'INFO',
            message: 'Detecting languages and frameworks',
            created_at: '2026-11-19T10:00:02Z',
          },
          'workflow.node.started'
        );
      }
    });

    // Verify event is rendered in log view
    await waitFor(() => {
      expect(screen.getByText('Detecting languages and frameworks')).toBeInTheDocument();
      expect(screen.getByText('#003')).toBeInTheDocument();
    });
  });

  it('does not connect to live SSE for terminal (completed) runs and shows REPLAY', async () => {
    const run = {
      id: 'completed-run-456',
      command: 'inspect',
      status: 'completed',
      duration_seconds: 35.2,
      started_at: '2026-11-19T10:00:00Z',
      completed_at: '2026-11-19T10:00:35Z',
    };

    render(<RunObservabilityPanel run={run} />);

    await waitFor(() => {
      expect(screen.getByText('REPLAY / PERSISTED')).toBeInTheDocument();
      expect(runsApi.connectRunEventStream).not.toHaveBeenCalled();
    });
  });

  it('filters log events by search query and severity', async () => {
    const run = {
      id: 'test-run-123',
      command: 'inspect',
      status: 'completed',
    };

    render(<RunObservabilityPanel run={run} />);

    await waitFor(() => {
      expect(screen.getByText('Repository discovery complete')).toBeInTheDocument();
    });

    // Filter by search query
    const searchInput = screen.getByPlaceholderText(/search logs/i);
    fireEvent.change(searchInput, { target: { value: 'complete' } });

    expect(screen.getByText('Repository discovery complete')).toBeInTheDocument();
    expect(screen.queryByText('Starting repository discovery')).not.toBeInTheDocument();

    // Reset search
    fireEvent.change(searchInput, { target: { value: '' } });

    // Filter by ERROR severity (none present)
    const errorFilterBtn = screen.getByRole('button', { name: /^error$/i });
    fireEvent.click(errorFilterBtn);

    expect(screen.getByText(/no events match/i)).toBeInTheDocument();
  });

  it('copies filtered logs to clipboard when copy button is clicked', async () => {
    // Mock navigator.clipboard
    const originalClipboard = navigator.clipboard;
    const writeTextMock = vi.fn().mockResolvedValue();
    Object.assign(navigator, {
      clipboard: {
        writeText: writeTextMock,
      },
    });

    const run = {
      id: 'test-run-123',
      command: 'inspect',
      status: 'completed',
    };

    render(<RunObservabilityPanel run={run} />);

    await waitFor(() => {
      expect(screen.getByText('Repository discovery complete')).toBeInTheDocument();
    });

    const copyBtn = screen.getByRole('button', { name: /copy/i });
    fireEvent.click(copyBtn);

    expect(writeTextMock).toHaveBeenCalled();
    expect(writeTextMock.mock.calls[0][0]).toContain('Repository discovery complete');

    // Restore
    Object.assign(navigator, { clipboard: originalClipboard });
  });

  it('closes SSE stream cleanly on component unmount', async () => {
    const run = {
      id: 'test-run-123',
      command: 'inspect',
      status: 'running',
    };

    const { unmount } = render(<RunObservabilityPanel run={run} />);

    await waitFor(() => {
      expect(runsApi.connectRunEventStream).toHaveBeenCalled();
    });

    unmount();

    expect(mockStreamClose).toHaveBeenCalled();
  });
});
