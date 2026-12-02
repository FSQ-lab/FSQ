export type PlatformId = 'android' | 'web' | 'windows' | 'macos';
export type QuickTestPlatformId = PlatformId | 'ios';
export type RunMode = 'explore' | 'strict';
export type TaskStatus =
  | 'preparing'
  | 'running'
  | 'finalizing'
  | 'success'
  | 'failed'
  | 'inconclusive'
  | 'cancelled'
  | 'error';
export type EvidenceTab = 'screen' | 'ui-tree' | 'logs' | 'case-yaml';
export type LoadState = 'idle' | 'loading' | 'ready' | 'error';

export interface ApiErrorBody {
  code: string;
  message: string;
  action: string;
  details?: unknown;
}

export interface PlatformOption<P extends QuickTestPlatformId = PlatformId> { id: P; label: string }
interface ActiveTaskFields {
  requestId: string;
  runId: string | null;
  workspaceName: string | null;
  targetId: string | null;
  application?: string | null;
  platformRevision?: string | null;
  mode: RunMode;
  status: TaskStatus;
}
/** An iOS task is never runnable Case Manager selection. */
export type ActiveTaskSummary = ActiveTaskFields & (
  | { platform: PlatformId; workflow?: 'quick-test' | 'case-manager' }
  | { platform: 'ios'; workflow: 'quick-test' }
);
export interface BootstrapResponse {
  apiVersion: string;
  platforms: PlatformOption[];
  quickTestPlatforms?: PlatformOption<QuickTestPlatformId>[];
  busy: boolean;
  activeTask: ActiveTaskSummary | null;
}

export type ReadinessStatus = 'ready' | 'unavailable' | 'error';
export type DiagnosticStatus = ReadinessStatus | 'not_applicable' | 'pending';
export interface ReadinessRecord { status: ReadinessStatus; message: string; action: string }
export interface PrerequisiteRecord { identifier: string; code?: string | null; status: DiagnosticStatus; message: string; action?: string | null; commands: string[] }
export interface DiagnosticDetail { status: DiagnosticStatus; code: string | null; message: string; action: string }
export interface RawDiagnosticDetail { status: DiagnosticStatus; code: string | null; message: string | null; action: string | null }
export interface QuickDiagnostics {
  workspaceName: null;
  platformId: QuickTestPlatformId;
  workspace: DiagnosticDetail;
  platform: DiagnosticDetail;
  provider: DiagnosticDetail;
  target: DiagnosticDetail;
  strict: DiagnosticDetail;
  prerequisites: (PrerequisiteRecord & { code: string | null; action: string | null })[];
  commands: Record<'caseCreate' | 'caseTest' | 'caseTestSuggest' | 'prepare', DiagnosticDetail>;
  checks: Record<'configuration' | 'runtime' | 'target_configuration' | 'target_availability' | 'strict_core' | 'provider' | 'suggestion_analyzer' | 'dynamic_agent', RawDiagnosticDetail>;
  status: 'ready' | 'partial' | 'unavailable' | 'pending';
  checkedAt: string;
  targetId?: string | null;
}
export interface ReadinessResponse {
  workspaceName: string;
  platformId: PlatformId;
  workspace: ReadinessRecord;
  platform: ReadinessRecord;
  provider: ReadinessRecord;
  target: ReadinessRecord;
  strict: ReadinessRecord;
  prerequisites?: PrerequisiteRecord[];
  commands?: {caseCreate: ReadinessRecord; caseTest: ReadinessRecord};
  checkedAt?: string;
  targetId?: string | null;
}

export interface TargetRecord {
  id: string;
  label: string;
  description: string;
  status: string;
  selectable: boolean;
  isDefault: boolean;
  metadata: Record<string, unknown>;
}
export interface TargetsResponse { platform: PlatformId; targetLabel: string; targets: TargetRecord[] }

export interface CaseRecord {
  path: string;
  id: string;
  name: string;
  platform: PlatformId | null;
  commandCount: number;
  requiresAiAssertion: boolean;
  validationStatus: 'validated' | 'invalid' | string;
  selectable: boolean;
  diagnostics: string[];
}
export interface CasesResponse { platform: PlatformId; cases: CaseRecord[]; truncated: boolean }

export interface TimelineEvent {
  sequence: number;
  time?: string | null;
  phase?: string;
  stepId?: string;
  label?: string;
  tool?: string | null;
  status?: string;
  durationMs?: number | null;
  message?: string;
  level?: string;
  payload?: unknown;
  toolCallId?: string;
  toolArguments?: unknown;
  toolOutputPreview?: unknown;
}
export interface StrictCaseStep {
  aggregateStatus?: string;
  evidenceErrors?: Record<string, unknown>[];
  stepId: string;
  sourceStepId?: string;
  stepExecutionId?: string | null;
  invocationPath?: string[];
  skipReason?: string | null;
  blockedByStep?: string | null;
  attemptIndex?: number;
  maxAttempts?: number;
  attempts?: Record<string, unknown>[];
  index: number;
  authoredActionName: string;
  actionName: string;
  kind: string;
  status?: string;
  durationMs?: number | null;
  failureCategory?: string | null;
  message?: string | null;
}
export type RunSnapshot = ActiveTaskSummary & {
  error?: ApiErrorBody | null;
  suggestedCaseName?: string | null;
  recordingDraft?: boolean | null;
  source: {
    goal?: string;
    app?: string;
    sandbox?: 'wsb';
    casePath?: string;
    caseName?: string;
    caseYaml?: string;
    caseContent?: string;
    caseSteps?: StrictCaseStep[];
    baselineRunId?: string;
    baselineDurationMs?: number;
  };
  startedAt: string;
  completedAt: string | null;
  cancelRequested: boolean;
  events: TimelineEvent[];
  activeStep: { stepId: string; label?: string } | null;
  result: Record<string, unknown> | null;
  summary: string;
  screenshotRevision: number;
  uiSnapshotRevision: number;
  evidenceAvailable: boolean;
  reportAvailable: boolean;
  terminal: boolean;
}
export type StartRunPayload =
  | { mode: 'explore'; workspaceName: string; platform: PlatformId; targetId: string; goal: string }
  | { mode: 'strict'; workspaceName: string; platform: PlatformId; targetId: string; casePath: string };
export interface StartRunResponse { requestId: string }
export type QuickTestPayload =
  | { platform: 'android' | 'ios' | 'web'; targetId: string; goal: string; app?: string }
  | { platform: 'windows'; goal: string; app?: string; sandbox?: 'wsb' }
  | { platform: 'macos'; goal: string; app?: string };
export interface QuickTestNameSuggestionResponse {
  suggested: boolean;
  module: string;
  slug: string;
  path: string;
  title?: string | null;
  reason?: string;
}
export interface QuickTestSaveCasePayload {
  runId?: string;
  requestId?: string;
  module: string;
  slug: string;
  updateProjectConfig?: boolean;
}
export interface QuickTestSaveCaseResponse {
  status: 'created' | 'unchanged';
  path: string;
  module: string;
  slug: string;
  platform: QuickTestPlatformId;
  projectConfigUpdated: boolean;
  message: string;
}
export interface QuickTestProjectCase {
  path: string;
  platform: QuickTestPlatformId | null;
  module: string;
  slug: string;
  name: string;
  description: string | null;
  appId: string | null;
  commandCount: number;
  requiresAiAssertion: boolean;
  validationStatus: 'validated' | 'invalid';
  selectable: boolean;
  diagnostics: string[];
  yamlPreview: string | null;
}
export interface QuickTestProjectCaseGroup {
  platform: string;
  module: string;
  cases: QuickTestProjectCase[];
}
export interface QuickTestCasesResponse {
  root: string;
  cases: QuickTestProjectCase[];
  groups: QuickTestProjectCaseGroup[];
  truncated: boolean;
}
export interface QuickTestReplayPayload {
  casePath: string;
  app?: string;
  device?: string;
  sandbox?: 'wsb';
  baselineRunId?: string;
  baselineDurationMs?: number;
}
export interface QuickTestReplayBatchPayload {
  casePaths: string[];
  app?: string;
  device?: string;
  sandbox?: 'wsb';
  failFast?: boolean;
}
export interface QuickTestReplayBatchCaseResult {
  casePath: string;
  caseName: string;
  caseId: string;
  platform: QuickTestPlatformId;
  status: 'pending' | 'running' | 'success' | 'failed' | 'inconclusive' | 'cancelled' | 'error' | 'skipped';
  runId: string | null;
  reportPath: string | null;
  durationMs: number | null;
  diagnosisSummary: string | null;
  errorMessage: string | null;
  warnings: string[];
}
export interface QuickTestReplayBatchSnapshot {
  batchId: string;
  platform: QuickTestPlatformId;
  status: 'running' | 'success' | 'failed' | 'inconclusive' | 'cancelled' | 'error';
  terminal: boolean;
  cancelRequested: boolean;
  failFast: boolean;
  sandbox: 'wsb' | null;
  total: number;
  completed: number;
  passed: number;
  failed: number;
  inconclusive: number;
  error: number;
  skipped: number;
  durationMs: number | null;
  startedAt: string;
  completedAt: string | null;
  currentCasePath: string | null;
  currentIndex: number | null;
  suiteId: string | null;
  suiteResultPath: string | null;
  summary: string;
  cases: QuickTestReplayBatchCaseResult[];
  warnings: string[];
  errorDetail?: ApiErrorBody | null;
}
export interface QuickTestChoice {
  id: string;
  label: string;
  selectable: boolean;
  status: ReadinessStatus;
  kind?: 'simulator' | 'device' | null;
  state?: 'booted' | 'shutdown' | 'connected' | 'unavailable' | 'unknown' | null;
}
export interface QuickTestContext {
  platform: QuickTestPlatformId;
  targetId: string | null;
  canStart: boolean;
  choices: QuickTestChoice[];
  checks: { id: string; status: DiagnosticStatus; message: string; action: string }[];
  diagnostics: QuickDiagnostics | null;
}
export interface UiSnapshotResponse {
  revision: number;
  timestamp: string | null;
  stepId: string | null;
  mimeType: string;
  format: string;
  content: string;
}
export interface StepArtifact {
  redacted?: boolean;
  transformed?: boolean;
  displayTransformed?: boolean;
  coverage?: ReportFact;
  compaction?: ReportFact;
  captureOccurrence?: number | null;
  stepExecutionId?: string | null;
  availability?: string;
  unavailableReason?: string | null;
  normalizedContent?: string;
  artifactId?: string;
  captureReason?: string;
  attemptIndex?: number;
  truncated?: boolean;
  kind: 'screenshot' | 'ui_snapshot';
  phase: string;
  timestamp: string | null;
  mimeType: string;
  format?: string;
  contentBase64?: string;
  content?: string;
  error?: string;
  sizeBytes?: number;
}
export interface StepArtifactsResponse {
  comparison?: ReportFact | null;
  available: boolean;
  stepId: string;
  artifacts: StepArtifact[];
  message: string | null;
}
export interface ReplayFrame {
  index: number;
  timestamp: number | null;
  mimeType: string;
  contentBase64?: string;
  error?: string;
  sizeBytes?: number;
}
export interface ReplayFramesResponse { available: boolean; frames: ReplayFrame[]; message: string | null }
export interface ReplayVideoResponse {
  available: boolean;
  videoUrl: string | null;
  mimeType?: string;
  sizeBytes?: number;
}
export interface SaveYamlResponse {
  outcome?: 'created' | 'unchanged';
  draft?: boolean;
  savedPath: string;
  message: string;
}
export interface SaveYamlPayload { caseName: string }

export interface OpenAIConfigPayload { modelName: string; apiKey: string }
export interface OpenAIProviderConfig extends OpenAIConfigPayload { type: 'openai' }
export interface OpenAIModelsResponse { models: { id: string; name: string }[] }
export interface DeepSeekConfigPayload { modelName: string; apiKey: string }
export interface DeepSeekProviderConfig extends DeepSeekConfigPayload { type: 'deepseek' }
export interface DeepSeekModelsResponse { models: { id: string; name: string }[] }
export interface GoogleGeminiConfigPayload { modelName: string; apiKey: string }
export interface GoogleGeminiProviderConfig extends GoogleGeminiConfigPayload { type: 'google_gemini' }
export interface GoogleGeminiModelsResponse { models: { id: string; name: string }[] }
export type KimiRegion = 'cn' | 'global';
export interface KimiModelsPayload { region: KimiRegion; apiKey: string }
export interface KimiConfigPayload extends KimiModelsPayload { modelName: string }
export interface KimiProviderConfig extends KimiConfigPayload { type: 'kimi' }
export interface KimiModelsResponse { models: { id: string; name: string }[] }
export interface AzureProviderConfig {
  type: 'azure_openai';
  modelName: string;
  baseUrl: string;
  apiKey: string;
}
export interface GitHubProviderConfig {
  type: 'github_copilot';
  modelName: string;
  sessionStatus: 'configured';
}
export type ProviderConfig = OpenAIProviderConfig | AzureProviderConfig | DeepSeekProviderConfig | GoogleGeminiProviderConfig | KimiProviderConfig | GitHubProviderConfig;
export type ConfigResponse =
  | { configured: false; provider: null }
  | { configured: true; provider: ProviderConfig };
export interface AzureConfigPayload { baseUrl: string; modelName: string; apiKey: string }
export interface GitHubCopilotModel { id: string; name: string }
export type ProviderSessionStatus = 'not_configured' | 'session_available' | 'sign_in_required' | 'temporarily_unavailable';
export interface ProviderStatusResponse {
  configured: boolean;
  provider: ProviderConfig['type'] | null;
  modelName: string | null;
  sessionStatus: ProviderSessionStatus;
  authenticated: boolean;
  message: string;
  action?: string;
}
export interface GitHubModelsResponse {
  modelName: string;
  sessionStatus: 'session_available';
  models: GitHubCopilotModel[];
}
export type GitHubDeviceFlowResponse =
  | { authRequestId: string; status: 'waiting'; verificationUri: string; userCode: string; expiresAt: string; pollIntervalSeconds: number; message?: string }
  | { authRequestId: string; status: 'loading_models'; expiresAt: string; pollIntervalSeconds: number; message?: string }
  | { authRequestId: string; status: 'ready'; expiresAt: string; models: GitHubCopilotModel[]; message?: string }
  | { authRequestId: string; status: 'model_error'; expiresAt: string; message: string }
  | { authRequestId: string; status: 'success' | 'failed' | 'expired' | 'cancelled'; message?: string };
export interface ConnectionTestResponse {
  success: true;
  provider: 'openai' | 'azure_openai' | 'deepseek' | 'google_gemini' | 'kimi' | 'github_copilot';
  modelName: string;
  durationMs: number;
}

export interface AndroidWorkspaceTarget { appId: string }
export type WebBrowserChannel = 'chromium' | 'chrome' | 'chrome-beta' | 'chrome-dev' | 'chrome-canary' | 'msedge' | 'msedge-beta' | 'msedge-dev' | 'msedge-canary';
export interface WebWorkspaceTarget { browserChannel: WebBrowserChannel; browserExecutablePath: string }
export interface WebWorkspaceTargetInput { browserChannel: WebBrowserChannel; browserExecutablePath?: string }
export interface WindowsWorkspaceTarget { appPath: string; windowTitleRe?: string; launchArgs: string }
export interface MacOSWorkspaceTarget { bundleId?: string; appPath?: string }
export type WorkspaceTarget = AndroidWorkspaceTarget | WebWorkspaceTarget | WindowsWorkspaceTarget | MacOSWorkspaceTarget;
export type WorkspaceTargetInput = AndroidWorkspaceTarget | WebWorkspaceTargetInput | WindowsWorkspaceTarget | MacOSWorkspaceTarget;

interface WorkspaceStatusBase {
  name: string;
  rootPath: string;
  status: 'available' | 'partial' | 'unavailable';
  message: string;
  action?: string;
}
interface WorkspacePlatformStatusBase {
  platform: PlatformId;
  configPath: string;
  status: 'available' | 'unavailable';
  message: string;
  action?: string;
  diagnosticAvailable?: boolean;
  repairAvailable?: boolean;
}
export interface WorkspaceRegistryEntry extends WorkspaceStatusBase {
  platforms: WorkspacePlatformStatusBase[];
}
export interface WorkspaceListResponse { workspaces: WorkspaceRegistryEntry[] }

export interface WorkspacePlatformSummary extends WorkspacePlatformStatusBase {
  target?: WorkspaceTarget;
  env?: { name: string; configured: true }[];
  revision?: string;
}
export interface WorkspaceDetail extends WorkspaceStatusBase {
  platforms: WorkspacePlatformSummary[];
}
export interface WorkspacePlatformDetail {
  name: string;
  rootPath: string;
  configPath: string;
  platform: PlatformId;
  target: WorkspaceTarget;
  env: Record<string, string>;
  revision: string;
}
export interface CreateWorkspacePayload {
  name: string;
  selectedPath: string;
  platforms: { platform: PlatformId; target: WorkspaceTargetInput; env: Record<string, string> }[];
}
export type WorkspaceParentDirectoryPickerResponse =
  | { status: 'selected'; selectedPath: string; isEmpty: boolean }
  | { status: 'cancelled' };
export interface AddWorkspacePlatformPayload {
  platform: PlatformId;
  target: WorkspaceTargetInput;
  env: Record<string, string>;
}
export interface UpdateWorkspacePlatformPayload {
  target: WorkspaceTargetInput;
  env: Record<string, string>;
  expectedRevision: string;
}
export interface WorkspacePlatformMutationResponse {
  workspace: WorkspaceDetail;
  platform: WorkspacePlatformDetail;
}
export interface WorkspaceEntry {
  path: string;
  name: string;
  kind: 'directory' | 'file';
  size: number | null;
  modifiedTime: string;
}
export interface WorkspaceEntriesResponse {
  path: string;
  entries: WorkspaceEntry[];
  truncated: boolean;
}
export interface WorkspaceFileResponse {
  path: string;
  name: string;
  mediaType: string;
  presentation: 'markdown' | 'code';
  size: number;
  lineCount: number;
  modifiedTime: string;
  content: string;
}

export interface RequestResource<T> {
  state: LoadState;
  data: T | null;
  error: ApiErrorBody | null;
}
export type ReportFact = Record<string, unknown>;
export interface PublicRunReport {
  schema_version: 'fsq.report/v1';
  run: ReportFact; source: ReportFact; execution: ReportFact; verification: ReportFact; evidence: ReportFact; processing: ReportFact;
  steps: ReportFact[]; tool_calls: ReportFact[]; logs: ReportFact[]; artifacts: ReportFact[];
  metrics: ReportFact; lineage: ReportFact; comparison: ReportFact; warnings: unknown[];
}
export interface RunReportResponse { workspace: string; run_id: string; platform: QuickTestPlatformId; report: PublicRunReport; warnings: unknown[] }
export interface HistoryRun { result?: ReportFact | null; evidence?: ReportFact | null; liveness?: string | null; persisted_status?: string | null; run_id: string; platform: PlatformId; mode?: string | null; status: string | null; started_at?: string | null; duration_ms?: number | null; source?: ReportFact | null; warnings: unknown[] }
export interface HistoryResponse { workspace: string; platforms: PlatformId[]; filters: ReportFact; matched_count: number; returned_count: number; truncated: boolean; runs: HistoryRun[]; warnings: unknown[] }
export type ReportFormat = 'json' | 'junit' | 'html' | 'bundle';
export interface ReportExportResponse { run_id: string; platform: PlatformId; export_id: string; format: ReportFormat; files: { file_id: string; name: string; mime_type: string; size_bytes: number; sha256?: string; download_url: string }[]; warnings: unknown[] }
