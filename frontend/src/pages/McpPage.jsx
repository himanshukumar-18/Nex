import React, { useState, useEffect, useCallback, useMemo } from 'react';
import PageHeader from '@/layouts/PageHeader';
import Breadcrumb from '@/layouts/Breadcrumb';
import Badge from '@/components/ui/Badge';
import Button from '@/components/ui/Button';
import Tabs from '@/components/ui/Tabs';
import Input from '@/components/ui/Input';
import Select from '@/components/ui/Select';
import Modal from '@/components/ui/Modal';
import ConfirmDialog from '@/components/ui/ConfirmDialog';
import Skeleton from '@/components/ui/Skeleton';
import Alert from '@/components/feedback/Alert';
import EmptyState from '@/components/feedback/EmptyState';
import {
  Table,
  TableHeader,
  TableBody,
  TableRow,
  TableHead,
  TableCell,
} from '@/components/ui/Table';
import { mcpApi } from '@/services/mcpApi';
import {
  Plug,
  Wrench,
  ShieldCheck,
  Clock,
  Activity,
  Plus,
  RefreshCw,
  Trash2,
  Power,
  PowerOff,
  CheckCircle2,
  XCircle,
  Search,
  KeyRound,
  Stethoscope,
} from 'lucide-react';

const TRANSPORT_OPTIONS = [
  { value: 'streamable_http', label: 'Streamable HTTP (Remote HTTPS)' },
  { value: 'internal_adapter', label: 'Internal NEX Built-in Adapter' },
  { value: 'stdio', label: 'STDIO Subprocess (Admin Only)' },
];

const ADAPTER_OPTIONS = [
  { value: 'github', label: 'GitHub Repository & PR Adapter' },
  { value: 'filesystem', label: 'Workspace-Bounded Filesystem' },
  { value: 'database', label: 'Read-Only Database Explorer' },
  { value: 'docker', label: 'Read-Only Container Proxy' },
  { value: 'browser', label: 'Allowlisted Browser Inspector' },
];

const RISK_OPTIONS = [
  { value: 'read', label: 'Read-Only (Lowest Risk)' },
  { value: 'write', label: 'Write (Requires Explicit Permission)' },
  { value: 'sensitive', label: 'Sensitive (Always Requires Human Approval)' },
];

const AUTH_OPTIONS = [
  { value: 'none', label: 'None / Public' },
  { value: 'bearer_env', label: 'Bearer Token from Host Env Var' },
  { value: 'header_env', label: 'Custom Header from Host Env Var' },
  { value: 'secret_file', label: 'Mounted Secret File (MCP_SECRETS_DIR)' },
  { value: 'github_app', label: 'Reuse NEX GitHub App Token' },
  { value: 'encrypted_token', label: 'Encrypted Token (Write-Only Fernet)' },
];

const ACCESS_OPTIONS = [
  { value: 'read', label: 'Read' },
  { value: 'write', label: 'Write' },
  { value: 'admin', label: 'Admin' },
  { value: 'deny', label: 'Deny (Always Wins)' },
];

function statusBadge(statusVal) {
  const st = String(statusVal || 'disconnected').toLowerCase();
  switch (st) {
    case 'connected':
    case 'succeeded':
    case 'approved':
      return <Badge variant="success" size="sm" dot>{st.toUpperCase()}</Badge>;
    case 'pending':
    case 'awaiting_approval':
    case 'connecting':
      return <Badge variant="warning" size="sm" dot>{st.replace(/_/g, ' ').toUpperCase()}</Badge>;
    case 'error':
    case 'failed':
    case 'rejected':
    case 'blocked':
    case 'timeout':
      return <Badge variant="danger" size="sm" dot>{st.toUpperCase()}</Badge>;
    default:
      return <Badge variant="outline" size="sm">{st.replace(/_/g, ' ').toUpperCase()}</Badge>;
  }
}

function riskBadge(riskVal) {
  const r = String(riskVal || 'read').toLowerCase();
  if (r === 'sensitive') return <Badge variant="danger" size="sm">SENSITIVE</Badge>;
  if (r === 'write') return <Badge variant="warning" size="sm">WRITE</Badge>;
  return <Badge variant="cyan" size="sm">READ</Badge>;
}

const INITIAL_SERVER_FORM = {
  name: '',
  slug: '',
  description: '',
  transport: 'streamable_http',
  endpoint_url: '',
  adapter_name: 'github',
  command: '',
  args_text: '',
  working_dir: '',
  default_risk_level: 'read',
  allowed_domains_text: '',
  auth_type: 'none',
  header_name: 'Authorization',
  env_var_name: '',
  secret_path: '',
  raw_secret: '',
};

const INITIAL_PERM_FORM = {
  server_id: '',
  role: 'developer',
  access_level: 'read',
};

export function McpPage() {
  const [activeTab, setActiveTab] = useState('servers');
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [bannerError, setBannerError] = useState(null);
  const [bannerSuccess, setBannerSuccess] = useState(null);

  const [servers, setServers] = useState([]);
  const [tools, setTools] = useState([]);
  const [permissionsList, setPermissionsList] = useState([]);
  const [approvals, setApprovals] = useState([]);
  const [executions, setExecutions] = useState([]);

  const [toolSearch, setToolSearch] = useState('');
  const [toolRiskFilter, setToolRiskFilter] = useState('');
  const [busyActionId, setBusyActionId] = useState(null);

  const [registerOpen, setRegisterOpen] = useState(false);
  const [serverForm, setServerForm] = useState(INITIAL_SERVER_FORM);
  const [formSubmitting, setFormSubmitting] = useState(false);

  const [permModalOpen, setPermModalOpen] = useState(false);
  const [permForm, setPermForm] = useState(INITIAL_PERM_FORM);

  const [deleteTarget, setDeleteTarget] = useState(null);

  const fetchAll = useCallback(async (isRefresh = false) => {
    if (isRefresh) {
      setRefreshing(true);
    } else {
      setLoading(true);
    }

    try {
      const [srvRes, toolRes, permRes, apprRes, execRes] = await Promise.allSettled([
        mcpApi.getServers(),
        mcpApi.getTools(),
        mcpApi.getPermissions(),
        mcpApi.getApprovals(),
        mcpApi.getExecutions(),
      ]);

      if (srvRes.status === 'fulfilled') setServers(srvRes.value?.servers || []);
      if (toolRes.status === 'fulfilled') setTools(toolRes.value?.tools || []);
      if (permRes.status === 'fulfilled') setPermissionsList(permRes.value?.permissions || []);
      if (apprRes.status === 'fulfilled') setApprovals(apprRes.value?.approvals || []);
      if (execRes.status === 'fulfilled') setExecutions(execRes.value?.executions || []);
    } catch (err) {
      setBannerError(err?.message || 'Failed to load MCP telemetry.');
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    fetchAll(false);
  }, [fetchAll]);

  const pendingApprovals = useMemo(
    () => approvals.filter((a) => a.status === 'pending'),
    [approvals]
  );

  const filteredTools = useMemo(() => {
    const q = toolSearch.trim().toLowerCase();
    return tools.filter((t) => {
      if (toolRiskFilter && t.risk_level !== toolRiskFilter) return false;
      if (q) {
        const hay = `${t.namespaced_name} ${t.description || ''}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [tools, toolSearch, toolRiskFilter]);

  const handleRegisterServer = async (e) => {
    e.preventDefault();
    setFormSubmitting(true);
    setBannerError(null);
    setBannerSuccess(null);

    try {
      const argsList = serverForm.args_text
        .split(/\s+/)
        .map((s) => s.trim())
        .filter(Boolean);
      const domains = serverForm.allowed_domains_text
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean);

      const payload = {
        name: serverForm.name.trim(),
        slug: serverForm.slug.trim().toLowerCase(),
        description: serverForm.description.trim(),
        transport: serverForm.transport,
        endpoint_url: serverForm.transport === 'streamable_http' ? serverForm.endpoint_url.trim() : '',
        adapter_name: serverForm.transport === 'internal_adapter' ? serverForm.adapter_name : '',
        command: serverForm.transport === 'stdio' ? serverForm.command.trim() : '',
        args: serverForm.transport === 'stdio' ? argsList : [],
        working_dir: serverForm.working_dir.trim(),
        default_risk_level: serverForm.default_risk_level,
        allowed_domains: domains,
        credential: {
          auth_type: serverForm.auth_type,
          header_name: serverForm.header_name.trim() || 'Authorization',
          env_var_name: serverForm.env_var_name.trim(),
          secret_path: serverForm.secret_path.trim(),
          raw_secret: serverForm.raw_secret,
        },
      };

      const created = await mcpApi.createServer(payload);
      setRegisterOpen(false);
      setServerForm(INITIAL_SERVER_FORM);
      setBannerSuccess(`Registered MCP server '${created.slug}'.`);
      await fetchAll(true);
    } catch (err) {
      setBannerError(err?.message || err?.detail || 'Failed to register MCP server.');
    } finally {
      setFormSubmitting(false);
    }
  };

  const handleServerAction = async (srv, action) => {
    setBusyActionId(`${srv.id}:${action}`);
    setBannerError(null);
    setBannerSuccess(null);
    try {
      if (action === 'connect') {
        const res = await mcpApi.connectServer(srv.id);
        setBannerSuccess(`Connected '${srv.slug}' (${res?.sync?.total_tools ?? 0} tools).`);
      } else if (action === 'refresh') {
        const res = await mcpApi.refreshServer(srv.id);
        setBannerSuccess(`Refreshed '${srv.slug}' (${res?.sync?.total_tools ?? 0} tools).`);
      } else if (action === 'disconnect') {
        await mcpApi.disconnectServer(srv.id);
        setBannerSuccess(`Disconnected '${srv.slug}'.`);
      } else if (action === 'test') {
        const res = await mcpApi.testServer(srv.id);
        if (res?.ok) {
          setBannerSuccess(`Smoke test succeeded for '${srv.slug}' (${res.tool_count ?? 0} tools).`);
        } else {
          setBannerError(res?.error || `Smoke test failed for '${srv.slug}'.`);
        }
      }
      await fetchAll(true);
    } catch (err) {
      setBannerError(err?.message || `Action '${action}' failed for '${srv.slug}'.`);
    } finally {
      setBusyActionId(null);
    }
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget) return;
    setBusyActionId(`${deleteTarget.id}:delete`);
    try {
      await mcpApi.deleteServer(deleteTarget.id);
      setBannerSuccess(`Removed MCP server '${deleteTarget.slug}'.`);
      setDeleteTarget(null);
      await fetchAll(true);
    } catch (err) {
      setBannerError(err?.message || 'Failed to remove MCP server.');
    } finally {
      setBusyActionId(null);
    }
  };

  const handleToggleTool = async (tool) => {
    setBusyActionId(`tool:${tool.id}`);
    setBannerError(null);
    try {
      await mcpApi.updateTool(tool.id, { is_enabled: !tool.is_enabled });
      await fetchAll(true);
    } catch (err) {
      setBannerError(err?.message || `Failed to update tool '${tool.namespaced_name}'.`);
    } finally {
      setBusyActionId(null);
    }
  };

  const handleCreatePermission = async (e) => {
    e.preventDefault();
    setBannerError(null);
    try {
      await mcpApi.createPermission({
        server_id: permForm.server_id || (servers[0]?.id ?? ''),
        role: permForm.role,
        access_level: permForm.access_level,
      });
      setPermModalOpen(false);
      setPermForm(INITIAL_PERM_FORM);
      setBannerSuccess('Added MCP permission policy rule.');
      await fetchAll(true);
    } catch (err) {
      setBannerError(err?.message || 'Failed to create permission rule.');
    }
  };

  const handleDeletePermission = async (permId) => {
    try {
      await mcpApi.deletePermission(permId);
      await fetchAll(true);
    } catch (err) {
      setBannerError(err?.message || 'Failed to delete permission rule.');
    }
  };

  const handleApprovalDecision = async (approval, approved) => {
    setBusyActionId(`appr:${approval.id}`);
    setBannerError(null);
    try {
      await mcpApi.decideApproval(approval.id, {
        approved,
        reason: approved ? 'Approved via NEX MCP Dashboard' : 'Rejected via NEX MCP Dashboard',
      });
      setBannerSuccess(
        `MCP approval for '${approval.tool_name}' ${approved ? 'approved' : 'rejected'}.`
      );
      await fetchAll(true);
    } catch (err) {
      setBannerError(err?.message || 'Failed to record approval decision.');
    } finally {
      setBusyActionId(null);
    }
  };

  const connectedCount = useMemo(
    () => servers.filter((s) => s.status === 'connected').length,
    [servers]
  );

  const tabs = [
    { id: 'servers', label: 'MCP SERVERS', count: servers.length, icon: <Plug className="w-3.5 h-3.5" /> },
    { id: 'tools', label: 'DISCOVERED TOOLS', count: tools.length, icon: <Wrench className="w-3.5 h-3.5" /> },
    { id: 'permissions', label: 'PERMISSIONS', count: permissionsList.length, icon: <ShieldCheck className="w-3.5 h-3.5" /> },
    { id: 'approvals', label: 'APPROVALS', count: pendingApprovals.length, icon: <Clock className="w-3.5 h-3.5" /> },
    { id: 'executions', label: 'EXECUTION AUDIT', count: executions.length, icon: <Activity className="w-3.5 h-3.5" /> },
  ];

  return (
    <div className="flex flex-col gap-6" data-testid="mcp-page">
      <Breadcrumb items={[{ label: 'MCP Tool System' }]} />

      <PageHeader
        title="MCP TOOL SYSTEM & GOVERNANCE"
        description="Configure external Model Context Protocol servers, inspect discovered schemas, enforce least-privilege RBAC, and approve sensitive agent tool calls."
        badge={
          <Badge variant={connectedCount > 0 ? 'success' : 'outline'} dot>
            {connectedCount}/{servers.length} CONNECTED
          </Badge>
        }
        actions={
          <div className="flex items-center gap-2">
            <Button
              variant="outline"
              size="sm"
              leftIcon={<RefreshCw className={`w-3.5 h-3.5 ${refreshing ? 'animate-spin' : ''}`} />}
              onClick={() => fetchAll(true)}
              disabled={loading || refreshing}
            >
              {refreshing ? 'Syncing...' : 'Refresh'}
            </Button>
            <Button
              variant="primary"
              size="sm"
              leftIcon={<Plus className="w-3.5 h-3.5" />}
              onClick={() => setRegisterOpen(true)}
              data-testid="register-mcp-btn"
            >
              Register MCP Server
            </Button>
          </div>
        }
      />

      {bannerError && (
        <Alert variant="danger" title="MCP OPERATION NOTICE" onDismiss={() => setBannerError(null)}>
          {bannerError}
        </Alert>
      )}
      {bannerSuccess && (
        <Alert variant="success" title="MCP STATUS UPDATED" onDismiss={() => setBannerSuccess(null)}>
          {bannerSuccess}
        </Alert>
      )}

      {/* KPI Strip */}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <div className="p-3.5 bg-surface-elevated border border-border rounded">
          <div className="text-[10px] font-mono uppercase text-text-secondary">Registered Servers</div>
          <div className="text-xl font-mono font-bold text-text-primary mt-1">{servers.length}</div>
        </div>
        <div className="p-3.5 bg-surface-elevated border border-border rounded">
          <div className="text-[10px] font-mono uppercase text-text-secondary">Available Tools</div>
          <div className="text-xl font-mono font-bold text-accent-secondary mt-1">
            {tools.filter((t) => t.is_enabled && t.is_available).length}
          </div>
        </div>
        <div className="p-3.5 bg-surface-elevated border border-border rounded">
          <div className="text-[10px] font-mono uppercase text-text-secondary">Pending Approvals</div>
          <div className="text-xl font-mono font-bold text-status-warning mt-1">{pendingApprovals.length}</div>
        </div>
        <div className="p-3.5 bg-surface-elevated border border-border rounded">
          <div className="text-[10px] font-mono uppercase text-text-secondary">Audit Executions</div>
          <div className="text-xl font-mono font-bold text-text-primary mt-1">{executions.length}</div>
        </div>
      </div>

      <Tabs tabs={tabs} activeTab={activeTab} onChange={setActiveTab} />

      {/* Tab 1: Servers */}
      {activeTab === 'servers' && (
        <div className="flex flex-col gap-4">
          {loading ? (
            <div className="space-y-3">
              {[...Array(3)].map((_, i) => <Skeleton key={i} className="h-16 w-full" />)}
            </div>
          ) : servers.length === 0 ? (
            <EmptyState
              icon={<Plug className="w-6 h-6 text-accent-secondary" />}
              title="NO MCP SERVERS CONFIGURED"
              description="Register an HTTPS Streamable HTTP server or a built-in NEX adapter to expose policy-governed external tools to AI agents."
              action={
                <Button variant="primary" size="sm" onClick={() => setRegisterOpen(true)}>
                  Register First Server
                </Button>
              }
            />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>SERVER</TableHead>
                  <TableHead>TRANSPORT</TableHead>
                  <TableHead>STATUS</TableHead>
                  <TableHead>TOOLS</TableHead>
                  <TableHead>CREDENTIAL REF</TableHead>
                  <TableHead>RISK</TableHead>
                  <TableHead>ACTIONS</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {servers.map((srv) => {
                  const cred = srv.credential_summary || {};
                  return (
                    <TableRow key={srv.id}>
                      <TableCell>
                        <div className="flex flex-col">
                          <span className="font-semibold text-text-primary">{srv.name}</span>
                          <span className="font-mono text-[11px] text-accent-secondary">{srv.slug}</span>
                        </div>
                      </TableCell>
                      <TableCell className="font-mono text-xs text-text-secondary uppercase">
                        {srv.transport}
                        {srv.adapter_name ? ` (${srv.adapter_name})` : ''}
                      </TableCell>
                      <TableCell>{statusBadge(srv.status)}</TableCell>
                      <TableCell className="font-mono text-xs">{srv.tool_count ?? 0}</TableCell>
                      <TableCell className="font-mono text-[11px] text-text-secondary">
                        <div className="flex items-center gap-1.5">
                          <KeyRound className="w-3 h-3 text-accent-primary" />
                          <span>{cred.auth_type || 'none'}</span>
                          {cred.secret_fingerprint && (
                            <span className="text-[10px] opacity-70">{cred.secret_fingerprint}</span>
                          )}
                        </div>
                      </TableCell>
                      <TableCell>{riskBadge(srv.default_risk_level)}</TableCell>
                      <TableCell>
                        <div className="flex items-center gap-1.5 flex-wrap">
                          {srv.status === 'connected' ? (
                            <>
                              <Button
                                variant="outline"
                                size="sm"
                                onClick={() => handleServerAction(srv, 'refresh')}
                                disabled={busyActionId === `${srv.id}:refresh`}
                              >
                                Refresh
                              </Button>
                              <Button
                                variant="ghost"
                                size="sm"
                                onClick={() => handleServerAction(srv, 'disconnect')}
                                disabled={busyActionId === `${srv.id}:disconnect`}
                                leftIcon={<PowerOff className="w-3 h-3" />}
                              >
                                Disconnect
                              </Button>
                            </>
                          ) : (
                            <Button
                              variant="primary"
                              size="sm"
                              onClick={() => handleServerAction(srv, 'connect')}
                              disabled={busyActionId === `${srv.id}:connect`}
                              leftIcon={<Power className="w-3 h-3" />}
                            >
                              Connect
                            </Button>
                          )}
                          <Button
                            variant="outline"
                            size="sm"
                            onClick={() => handleServerAction(srv, 'test')}
                            disabled={busyActionId === `${srv.id}:test`}
                            leftIcon={<Stethoscope className="w-3 h-3" />}
                          >
                            Test
                          </Button>
                          <Button
                            variant="danger"
                            size="sm"
                            aria-label={`Remove ${srv.slug}`}
                            onClick={() => setDeleteTarget(srv)}
                          >
                            <Trash2 className="w-3 h-3" />
                          </Button>
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )}
        </div>
      )}

      {/* Tab 2: Tools */}
      {activeTab === 'tools' && (
        <div className="flex flex-col gap-4">
          <div className="flex flex-col sm:flex-row gap-3">
            <div className="flex-1">
              <Input
                placeholder="Search namespaced tool or description..."
                value={toolSearch}
                onChange={(e) => setToolSearch(e.target.value)}
                leftIcon={<Search className="w-4 h-4" />}
              />
            </div>
            <div className="w-full sm:w-56">
              <Select
                value={toolRiskFilter}
                onChange={(e) => setToolRiskFilter(e.target.value)}
                options={[
                  { value: '', label: 'All Risk Tiers' },
                  { value: 'read', label: 'Read-Only' },
                  { value: 'write', label: 'Write' },
                  { value: 'sensitive', label: 'Sensitive' },
                ]}
              />
            </div>
          </div>

          {filteredTools.length === 0 ? (
            <EmptyState
              icon={<Wrench className="w-6 h-6 text-text-secondary" />}
              title="NO DISCOVERED TOOLS"
              description="Connect a registered MCP server to discover its capabilities and tool schemas."
            />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>TOOL IDENTIFIER</TableHead>
                  <TableHead>SERVER</TableHead>
                  <TableHead>RISK</TableHead>
                  <TableHead>APPROVAL</TableHead>
                  <TableHead>STATE</TableHead>
                  <TableHead>CONTROL</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {filteredTools.map((tool) => (
                  <TableRow key={tool.id}>
                    <TableCell>
                      <div className="flex flex-col max-w-md">
                        <span className="font-mono text-xs font-bold text-accent-secondary">
                          {tool.namespaced_name}
                        </span>
                        <span className="text-[11px] text-text-secondary truncate">
                          {tool.description || 'No description provided'}
                        </span>
                      </div>
                    </TableCell>
                    <TableCell className="font-mono text-xs">{tool.server_slug}</TableCell>
                    <TableCell>{riskBadge(tool.risk_level)}</TableCell>
                    <TableCell>
                      <Badge variant={tool.requires_approval ? 'warning' : 'outline'} size="sm">
                        {tool.requires_approval ? 'HUMAN GATE' : 'AUTO'}
                      </Badge>
                    </TableCell>
                    <TableCell>
                      <Badge variant={tool.is_enabled && tool.is_available ? 'success' : 'outline'} size="sm">
                        {tool.is_enabled ? (tool.is_available ? 'ENABLED' : 'OFFLINE') : 'DISABLED'}
                      </Badge>
                    </TableCell>
                    <TableCell>
                      <Button
                        variant={tool.is_enabled ? 'outline' : 'primary'}
                        size="sm"
                        disabled={busyActionId === `tool:${tool.id}`}
                        onClick={() => handleToggleTool(tool)}
                      >
                        {tool.is_enabled ? 'Disable' : 'Enable'}
                      </Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div>
      )}

      {/* Tab 3: Permissions */}
      {activeTab === 'permissions' && (
        <div className="flex flex-col gap-4">
          <div className="flex justify-end">
            <Button
              variant="outline"
              size="sm"
              leftIcon={<Plus className="w-3.5 h-3.5" />}
              onClick={() => {
                setPermForm({
                  server_id: servers[0]?.id || '',
                  role: 'developer',
                  access_level: 'read',
                });
                setPermModalOpen(true);
              }}
              disabled={servers.length === 0}
            >
              Add Policy Rule
            </Button>
          </div>
          {permissionsList.length === 0 ? (
            <EmptyState
              icon={<ShieldCheck className="w-6 h-6 text-status-success" />}
              title="LEAST-PRIVILEGE DEFAULTS ACTIVE"
              description="No explicit override rules configured. Server owners and built-in least-privilege defaults govern access."
            />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>SERVER</TableHead>
                  <TableHead>SUBJECT / ROLE</TableHead>
                  <TableHead>ACCESS LEVEL</TableHead>
                  <TableHead>REPOSITORY</TableHead>
                  <TableHead>ACTIONS</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {permissionsList.map((perm) => (
                  <TableRow key={perm.id}>
                    <TableCell className="font-mono text-xs">{perm.server_slug}</TableCell>
                    <TableCell className="font-mono text-xs">
                      {perm.user_email || (perm.role ? `role:${perm.role}` : 'all')}
                    </TableCell>
                    <TableCell>
                      <Badge variant={perm.access_level === 'deny' ? 'danger' : 'cyan'} size="sm">
                        {String(perm.access_level).toUpperCase()}
                      </Badge>
                    </TableCell>
                    <TableCell className="text-xs text-text-secondary">
                      {perm.repository_name || 'All scoped repositories'}
                    </TableCell>
                    <TableCell>
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() => handleDeletePermission(perm.id)}
                      >
                        <Trash2 className="w-3.5 h-3.5 text-status-danger" />
                      </Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div>
      )}

      {/* Tab 4: MCP Approvals */}
      {activeTab === 'approvals' && (
        <div className="flex flex-col gap-4">
          {approvals.length === 0 ? (
            <EmptyState
              icon={<ShieldCheck className="w-6 h-6 text-status-success" />}
              title="NO MCP APPROVAL REQUESTS"
              description="Sensitive or write MCP tool executions awaiting human confirmation will appear here."
            />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>TOOL</TableHead>
                  <TableHead>SANITIZED ARGS</TableHead>
                  <TableHead>RISK</TableHead>
                  <TableHead>STATUS</TableHead>
                  <TableHead>DECISION</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {approvals.map((appr) => (
                  <TableRow key={appr.id}>
                    <TableCell className="font-mono text-xs font-semibold text-accent-secondary">
                      {appr.tool_name}
                    </TableCell>
                    <TableCell className="font-mono text-[11px] text-text-secondary max-w-xs truncate">
                      {JSON.stringify(appr.arguments_sanitized || {})}
                    </TableCell>
                    <TableCell>{riskBadge(appr.risk_level)}</TableCell>
                    <TableCell>{statusBadge(appr.status)}</TableCell>
                    <TableCell>
                      {appr.status === 'pending' ? (
                        <div className="flex items-center gap-1.5">
                          <Button
                            variant="primary"
                            size="sm"
                            leftIcon={<CheckCircle2 className="w-3 h-3" />}
                            disabled={busyActionId === `appr:${appr.id}`}
                            onClick={() => handleApprovalDecision(appr, true)}
                          >
                            Approve
                          </Button>
                          <Button
                            variant="danger"
                            size="sm"
                            leftIcon={<XCircle className="w-3 h-3" />}
                            disabled={busyActionId === `appr:${appr.id}`}
                            onClick={() => handleApprovalDecision(appr, false)}
                          >
                            Reject
                          </Button>
                        </div>
                      ) : (
                        <span className="text-xs font-mono text-text-secondary">
                          {appr.decision_reason || 'Recorded'}
                        </span>
                      )}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div>
      )}

      {/* Tab 5: Executions */}
      {activeTab === 'executions' && (
        <div className="flex flex-col gap-4">
          {executions.length === 0 ? (
            <EmptyState
              icon={<Activity className="w-6 h-6 text-text-secondary" />}
              title="NO MCP EXECUTIONS RECORDED"
              description="Immutable execution logs, policy denials, and timings will populate here once AI agents call MCP tools."
            />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>TOOL</TableHead>
                  <TableHead>STATUS</TableHead>
                  <TableHead>DURATION</TableHead>
                  <TableHead>PAYLOAD</TableHead>
                  <TableHead>DETAILS</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {executions.map((ex) => (
                  <TableRow key={ex.id}>
                    <TableCell className="font-mono text-xs text-text-primary">{ex.tool_name}</TableCell>
                    <TableCell>{statusBadge(ex.status)}</TableCell>
                    <TableCell className="font-mono text-xs text-text-secondary">
                      {ex.duration_ms != null ? `${Number(ex.duration_ms).toFixed(1)}ms` : '—'}
                    </TableCell>
                    <TableCell className="font-mono text-[11px] text-text-secondary">
                      {ex.request_bytes ?? 0}B / {ex.response_bytes ?? 0}B
                    </TableCell>
                    <TableCell className="text-xs text-text-secondary max-w-sm truncate">
                      {ex.error_message || ex.execution_id}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div>
      )}

      {/* Register MCP Server Modal */}
      <Modal
        isOpen={registerOpen}
        onClose={() => setRegisterOpen(false)}
        title="REGISTER MCP SERVER"
        description="Bind an external Streamable HTTP server or internal NEX adapter with non-plaintext credentials."
        maxWidth="max-w-2xl"
      >
        <form onSubmit={handleRegisterServer} className="p-5 flex flex-col gap-4">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <Input
              label="Server Name"
              required
              value={serverForm.name}
              onChange={(e) => setServerForm((s) => ({ ...s, name: e.target.value }))}
              placeholder="Production Docs MCP"
            />
            <Input
              label="Server Slug"
              required
              value={serverForm.slug}
              onChange={(e) => setServerForm((s) => ({ ...s, slug: e.target.value }))}
              placeholder="prod-docs"
            />
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <Select
              label="Transport"
              value={serverForm.transport}
              onChange={(e) => setServerForm((s) => ({ ...s, transport: e.target.value }))}
              options={TRANSPORT_OPTIONS}
            />
            <Select
              label="Default Risk Tier"
              value={serverForm.default_risk_level}
              onChange={(e) => setServerForm((s) => ({ ...s, default_risk_level: e.target.value }))}
              options={RISK_OPTIONS}
            />
          </div>

          {serverForm.transport === 'streamable_http' && (
            <Input
              label="HTTPS Endpoint URL"
              required
              value={serverForm.endpoint_url}
              onChange={(e) => setServerForm((s) => ({ ...s, endpoint_url: e.target.value }))}
              placeholder="https://mcp.example.com/v1"
            />
          )}

          {serverForm.transport === 'internal_adapter' && (
            <Select
              label="Built-in Adapter"
              value={serverForm.adapter_name}
              onChange={(e) => setServerForm((s) => ({ ...s, adapter_name: e.target.value }))}
              options={ADAPTER_OPTIONS}
            />
          )}

          {serverForm.transport === 'stdio' && (
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <Input
                label="Allowlisted Executable"
                required
                value={serverForm.command}
                onChange={(e) => setServerForm((s) => ({ ...s, command: e.target.value }))}
                placeholder="uvx"
              />
              <Input
                label="Static Arguments"
                value={serverForm.args_text}
                onChange={(e) => setServerForm((s) => ({ ...s, args_text: e.target.value }))}
                placeholder="-m mcp_server_example"
              />
            </div>
          )}

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <Select
              label="Credential Mechanism"
              value={serverForm.auth_type}
              onChange={(e) => setServerForm((s) => ({ ...s, auth_type: e.target.value }))}
              options={AUTH_OPTIONS}
            />
            {(serverForm.auth_type === 'bearer_env' || serverForm.auth_type === 'header_env') && (
              <Input
                label="Host Env Variable Name"
                required
                value={serverForm.env_var_name}
                onChange={(e) => setServerForm((s) => ({ ...s, env_var_name: e.target.value }))}
                placeholder="DOCS_MCP_TOKEN"
              />
            )}
            {serverForm.auth_type === 'secret_file' && (
              <Input
                label="Secret File Path"
                required
                value={serverForm.secret_path}
                onChange={(e) => setServerForm((s) => ({ ...s, secret_path: e.target.value }))}
                placeholder="docs_mcp_token.txt"
              />
            )}
            {serverForm.auth_type === 'encrypted_token' && (
              <Input
                label="Token (Encrypted Write-Only)"
                type="password"
                required
                value={serverForm.raw_secret}
                onChange={(e) => setServerForm((s) => ({ ...s, raw_secret: e.target.value }))}
                placeholder="Paste secret token..."
              />
            )}
          </div>

          <div className="flex justify-end gap-2 pt-2 border-t border-border">
            <Button type="button" variant="ghost" size="sm" onClick={() => setRegisterOpen(false)}>
              Cancel
            </Button>
            <Button type="submit" variant="primary" size="sm" isLoading={formSubmitting}>
              Save MCP Server
            </Button>
          </div>
        </form>
      </Modal>

      {/* Add Permission Rule Modal */}
      <Modal
        isOpen={permModalOpen}
        onClose={() => setPermModalOpen(false)}
        title="ADD MCP POLICY RULE"
        description="Assign least-privilege role access or explicit deny override."
      >
        <form onSubmit={handleCreatePermission} className="p-5 flex flex-col gap-4">
          <Select
            label="Target Server"
            value={permForm.server_id}
            onChange={(e) => setPermForm((p) => ({ ...p, server_id: e.target.value }))}
            options={servers.map((s) => ({ value: s.id, label: `${s.name} (${s.slug})` }))}
          />
          <Select
            label="User Role Scope"
            value={permForm.role}
            onChange={(e) => setPermForm((p) => ({ ...p, role: e.target.value }))}
            options={[
              { value: 'member', label: 'Member' },
              { value: 'developer', label: 'Developer' },
              { value: 'admin', label: 'Admin' },
              { value: '', label: 'All Roles' },
            ]}
          />
          <Select
            label="Access Level"
            value={permForm.access_level}
            onChange={(e) => setPermForm((p) => ({ ...p, access_level: e.target.value }))}
            options={ACCESS_OPTIONS}
          />
          <div className="flex justify-end gap-2 pt-2 border-t border-border">
            <Button type="button" variant="ghost" size="sm" onClick={() => setPermModalOpen(false)}>
              Cancel
            </Button>
            <Button type="submit" variant="primary" size="sm">
              Create Rule
            </Button>
          </div>
        </form>
      </Modal>

      <ConfirmDialog
        isOpen={Boolean(deleteTarget)}
        onClose={() => setDeleteTarget(null)}
        onConfirm={handleConfirmDelete}
        title="REMOVE MCP SERVER"
        description={`Disconnect and delete '${deleteTarget?.name || ''}' (${deleteTarget?.slug || ''})? Active agent runs will lose access to its tools.`}
        confirmText="Delete Server"
        variant="danger"
      />
    </div>
  );
}

export default McpPage;
