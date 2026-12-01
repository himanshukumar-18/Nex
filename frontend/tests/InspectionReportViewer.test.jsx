import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import InspectionReportViewer from '@/components/runs/InspectionReportViewer';

describe('InspectionReportViewer Component', () => {
  const mockReport = {
    schema_version: '1.0.0',
    summary: 'Modular monolithic codebase with high cohesion.',
    architecture_type: 'modular_monolith',
    technologies: [
      { name: 'Python', category: 'language', version: '3.12', source: 'pyproject.toml', confidence: 1.0 },
      { name: 'Django', category: 'framework', version: '5.1.2', source: 'pyproject.toml', confidence: 0.95 },
    ],
    key_components: [
      { name: 'Core API', file_count: 24, description: 'REST API endpoints and routes' },
    ],
    findings: [
      {
        id: 'SEC-01',
        severity: 'high',
        category: 'security',
        title: 'Missing CSRF validation on webhook endpoint',
        description: 'Webhook endpoint does not enforce CSRF tokens.',
        recommendation: 'Add @csrf_exempt with manual secret validation.',
        evidence: [
          {
            path: 'apps/api/views.py',
            line_start: 42,
            line_end: 50,
            snippet: 'def webhook_receiver(request):\n    pass',
            explanation: 'Receiver without header check',
          },
        ],
      },
      {
        id: 'ARCH-01',
        severity: 'info',
        category: 'architecture',
        title: 'Clean layer separation maintained',
        evidence: ['apps/core/models.py'],
      },
    ],
    assessment: {
      maintainability_score: 85,
      readiness_for_automation: 90,
      strengths: ['Decoupled domains', 'Comprehensive test coverage'],
      risks: ['Single database bottleneck'],
      next_recommended_actions: ['Add automated migration rollback checks'],
    },
    entry_points: ['manage.py', 'apps/api/urls.py'],
    integrations: ['PostgreSQL', 'Redis'],
    confidence: 'high',
    limitations: 'Dynamic imports not fully evaluated',
  };

  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders pending state when report is null or undefined', () => {
    render(<InspectionReportViewer report={null} />);
    expect(screen.getByTestId('inspection-report-pending')).toBeInTheDocument();
    expect(screen.getByText(/REPORT PENDING/i)).toBeInTheDocument();
  });

  it('renders summary and architecture badge', () => {
    render(<InspectionReportViewer report={mockReport} />);
    expect(screen.getByText('Modular monolithic codebase with high cohesion.')).toBeInTheDocument();
    expect(screen.getByText('MODULAR MONOLITH')).toBeInTheDocument();
    expect(screen.getByText('SCHEMA V1.0.0')).toBeInTheDocument();
  });

  it('renders technologies table', () => {
    render(<InspectionReportViewer report={mockReport} />);
    expect(screen.getByText(/Detected Technologies \(2\)/i)).toBeInTheDocument();
    expect(screen.getByText('Python')).toBeInTheDocument();
    expect(screen.getByText('Django')).toBeInTheDocument();
    expect(screen.getByText('3.12')).toBeInTheDocument();
    expect(screen.getByText('5.1.2')).toBeInTheDocument();
  });

  it('renders key components table', () => {
    render(<InspectionReportViewer report={mockReport} />);
    expect(screen.getByText(/Key Architectural Components \(1\)/i)).toBeInTheDocument();
    expect(screen.getByText('Core API')).toBeInTheDocument();
    expect(screen.getByText('REST API endpoints and routes')).toBeInTheDocument();
  });

  it('renders findings with severity badges and evidence snippet', () => {
    render(<InspectionReportViewer report={mockReport} />);
    expect(screen.getByText(/Evidence-Based Findings \(2\)/i)).toBeInTheDocument();
    expect(screen.getByText('SEC-01')).toBeInTheDocument();
    expect(screen.getAllByText('HIGH').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('SECURITY')).toBeInTheDocument();
    expect(screen.getByText('Missing CSRF validation on webhook endpoint')).toBeInTheDocument();
    expect(screen.getByText(/def webhook_receiver/i)).toBeInTheDocument();
  });

  it('renders verified GitHub commit blob links when repository and commit SHA exist', () => {
    const mockRepo = {
      html_url: 'https://github.com/nex-org/test-repo',
      full_name: 'nex-org/test-repo',
    };
    render(
      <InspectionReportViewer
        report={mockReport}
        repository={mockRepo}
        commitSha="abcdef1234567890"
      />
    );

    const githubLink = screen.getByRole('link', { name: /apps\/api\/views\.py:42-50/i });
    expect(githubLink).toBeInTheDocument();
    expect(githubLink).toHaveAttribute(
      'href',
      'https://github.com/nex-org/test-repo/blob/abcdef1234567890/apps/api/views.py#L42-L50'
    );
    expect(githubLink).toHaveAttribute('target', '_blank');
    expect(githubLink).toHaveAttribute('rel', 'noopener noreferrer');
  });

  it('renders fallback relative path with copy button when repository is not connected', () => {
    render(<InspectionReportViewer report={mockReport} repository={null} commitSha={null} />);
    expect(screen.queryByRole('link', { name: /apps\/api\/views\.py/i })).not.toBeInTheDocument();
    expect(screen.getByText('apps/api/views.py:42-50')).toBeInTheDocument();
  });

  it('renders engineering assessment scores, strengths, and risks', () => {
    render(<InspectionReportViewer report={mockReport} />);
    expect(screen.getByText('Engineering Assessment')).toBeInTheDocument();
    expect(screen.getByText('85/100')).toBeInTheDocument();
    expect(screen.getByText('90/100')).toBeInTheDocument();
    expect(screen.getByText('Decoupled domains')).toBeInTheDocument();
    expect(screen.getByText('Single database bottleneck')).toBeInTheDocument();
  });

  it('renders recommended next steps', () => {
    render(<InspectionReportViewer report={mockReport} />);
    expect(screen.getByText('Recommended Next Steps')).toBeInTheDocument();
    expect(screen.getByText('Add automated migration rollback checks')).toBeInTheDocument();
  });

  it('renders entry points, integrations, confidence, and limitations', () => {
    render(<InspectionReportViewer report={mockReport} />);
    expect(screen.getByText('manage.py')).toBeInTheDocument();
    expect(screen.getByText('apps/api/urls.py')).toBeInTheDocument();
    expect(screen.getByText('PostgreSQL')).toBeInTheDocument();
    expect(screen.getByText('Redis')).toBeInTheDocument();
    expect(screen.getAllByText('HIGH').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/Dynamic imports not fully evaluated/i)).toBeInTheDocument();
  });

  it('toggles raw JSON viewer on click', () => {
    render(<InspectionReportViewer report={mockReport} />);
    const toggleBtn = screen.getByTestId('raw-json-toggle');
    expect(toggleBtn).toHaveTextContent('VIEW RAW JSON');
    expect(screen.queryByTestId('raw-json-content')).not.toBeInTheDocument();

    fireEvent.click(toggleBtn);
    expect(toggleBtn).toHaveTextContent('HIDE RAW JSON');
    expect(screen.getByTestId('raw-json-content')).toBeInTheDocument();
  });

  it('supports copying JSON report to clipboard', () => {
    const writeTextMock = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, {
      clipboard: { writeText: writeTextMock },
    });

    render(<InspectionReportViewer report={mockReport} />);
    const copyBtn = screen.getByRole('button', { name: /Copy JSON/i });
    fireEvent.click(copyBtn);

    expect(writeTextMock).toHaveBeenCalledWith(expect.stringContaining('modular_monolith'));
  });
});
