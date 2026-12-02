import type {
  QuickTestContext, QuickTestPayload, QuickDiagnostics, QuickTestNameSuggestionResponse, QuickTestSaveCasePayload, QuickTestSaveCaseResponse, QuickTestCasesResponse, QuickTestReplayPayload, QuickTestReplayBatchPayload, QuickTestReplayBatchSnapshot,
  HistoryResponse, RunReportResponse, ReportExportResponse, ReportFormat,
  ApiErrorBody,
  AzureConfigPayload,
  DeepSeekConfigPayload,
  OpenAIConfigPayload,
  GoogleGeminiConfigPayload,
  KimiConfigPayload,
  KimiModelsPayload,
  OpenAIModelsResponse,
  BootstrapResponse,
  CasesResponse,
  ConfigResponse,
  ConnectionTestResponse,
  GitHubDeviceFlowResponse,
  GitHubModelsResponse,
  ProviderStatusResponse,
  PlatformId,
  QuickTestPlatformId,
  ReadinessResponse,
  ReplayFramesResponse,
  ReplayVideoResponse,
  SaveYamlResponse,
  SaveYamlPayload,
  RunSnapshot,
  StartRunPayload,
  StartRunResponse,
  TargetsResponse,
  StepArtifactsResponse,
  UiSnapshotResponse,
  WorkspaceDetail,
  WorkspaceEntriesResponse,
  WorkspaceFileResponse,
  WorkspaceListResponse,
  WorkspaceParentDirectoryPickerResponse,
  CreateWorkspacePayload,
  AddWorkspacePlatformPayload,
  UpdateWorkspacePlatformPayload,
  WorkspacePlatformDetail,
  WorkspacePlatformMutationResponse,
} from './types';

import { historyValid, publicReportValid, exportValid, diff as reportDiffValid } from './reportValidation';

const API_BASE = '/api/control-plane';

function validateHistory(value: unknown): HistoryResponse {
  if (!historyValid(value)) invalidResponse('history', 'Invalid persisted Run fields.');
  return value;
}
function validateRunReport(value: unknown): RunReportResponse {
  if (!record(value) || !string(value.workspace) || !string(value.run_id) || !quickTestPlatform(value.platform) || !publicReportValid(value.report) || !arrayOf(value.warnings,string)) invalidResponse('report', 'Invalid report fields.');
  if (value.report.run.run_id !== value.run_id || value.report.run.platform !== value.platform) invalidResponse('report', 'Mismatched report identity.');
  return value as unknown as RunReportResponse;
}
function validateReportExport(value: unknown): ReportExportResponse {
  if (!exportValid(value)) invalidResponse('export', 'Invalid report download mapping.');
  return value;
}
function validateQuickTestReplayBatch(value: unknown): QuickTestReplayBatchSnapshot {
  if (!record(value) || !string(value.batchId) || !quickTestPlatform(value.platform)
    || !string(value.status) || !bool(value.terminal) || !bool(value.cancelRequested)
    || typeof value.total !== 'number' || typeof value.completed !== 'number'
    || typeof value.passed !== 'number' || typeof value.failed !== 'number'
    || !Array.isArray(value.cases)) {
    invalidResponse('quick-test replay-batch', 'Invalid batch replay snapshot fields.');
  }
  return value as unknown as QuickTestReplayBatchSnapshot;
}
const platforms = new Set<PlatformId>(['android', 'web', 'windows', 'macos']);
const modes = new Set(['explore', 'strict']);
const statuses = new Set(['preparing', 'running', 'finalizing', 'success', 'failed', 'inconclusive', 'cancelled', 'error']);
const readinessStatuses = new Set(['ready', 'unavailable', 'error']);
const deviceFlowStatuses = new Set(['waiting', 'loading_models', 'ready', 'model_error', 'success', 'failed', 'expired', 'cancelled']);
const providerTypes = new Set(['openai', 'azure_openai', 'deepseek', 'google_gemini', 'kimi', 'github_copilot']);
const providerSessionStatuses = new Set(['not_configured', 'session_available', 'sign_in_required', 'temporarily_unavailable']);
const kimiRegions = new Set(['cn', 'global']);

export class ControlPlaneApiError extends Error {
  readonly status: number;
  readonly body: ApiErrorBody;

  constructor(status: number, body: ApiErrorBody) {
    super(body.message);
    this.name = 'ControlPlaneApiError';
    this.status = status;
    this.body = body;
  }
}

async function responseError(response: Response): Promise<ControlPlaneApiError> {
  const candidate: unknown = await response.json().catch(() => null);
  if (!record(candidate) || !string(candidate.code) || !string(candidate.message) || !string(candidate.action)) {
    return new ControlPlaneApiError(response.status, {
      code: 'invalid_error_response',
      message: 'The Control Plane server returned an invalid error response.',
      action: 'Recheck the server task state before retrying.',
    });
  }
  return new ControlPlaneApiError(response.status, {
    code: candidate.code,
    message: candidate.message,
    action: candidate.action,
    details: candidate.details,
  });
}

function invalidResponse(path: string, detail: string): never {
  throw new ControlPlaneApiError(200, {
    code: 'invalid_response',
    message: 'The Control Plane server returned an invalid response.',
    action: 'Restart or update the local Control Plane server and retry.',
    details: { path, detail },
  });
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}
function string(value: unknown): value is string { return typeof value === 'string'; }
function nullableString(value: unknown): value is string | null { return value === null || string(value); }
function bool(value: unknown): value is boolean { return typeof value === 'boolean'; }
function finiteNumber(value: unknown): value is number { return typeof value === 'number' && Number.isFinite(value); }
function nonNegativeInteger(value: unknown): value is number { return finiteNumber(value) && Number.isInteger(value) && value >= 0; }
function platform(value: unknown): value is PlatformId { return string(value) && platforms.has(value as PlatformId); }
function quickTestPlatform(value: unknown): value is QuickTestPlatformId { return value === 'ios' || platform(value); }
function iosUdid(value: unknown): value is string { return string(value) && value === value.trim() && /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(value); }
function arrayOf(value: unknown, predicate: (item: unknown) => boolean): boolean { return Array.isArray(value) && value.every(predicate); }
function hasOnlyKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  const allowed = new Set(keys);
  return Object.keys(value).every((key) => allowed.has(key)) && keys.every((key) => key in value);
}
function hasNoUnknownKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  const allowed = new Set(keys);
  return Object.keys(value).every((key) => allowed.has(key));
}

function activeTask(value: unknown): boolean {
  if (!record(value) || !string(value.requestId) || !nullableString(value.runId) || !quickTestPlatform(value.platform)
    || !string(value.mode) || !modes.has(value.mode) || !string(value.status) || !statuses.has(value.status)) return false;
  if (value.workflow !== 'quick-test' && value.workflow !== 'case-manager') return false;
  if (!nullableString(value.application) || !nullableString(value.platformRevision)) return false;
  if (value.workflow === 'quick-test') {
    const desktop = value.platform === 'windows' || value.platform === 'macos';
    const bound = value.runId !== null || value.workspaceName !== null;
    const validTarget = value.targetId === null
      ? !bound || desktop || value.mode === 'strict'
      : value.platform === 'ios' ? iosUdid(value.targetId) : string(value.targetId) && value.targetId.length > 0;
    return (value.mode === 'explore' || value.mode === 'strict') && nullableString(value.workspaceName) && nullableString(value.targetId)
      && (value.mode === 'strict' || value.runId === null || (string(value.workspaceName) && value.workspaceName.length > 0))
      && validTarget;
  }
  return platform(value.platform) && string(value.workspaceName) && string(value.targetId);
}

const diagnosticStatuses = new Set(['ready', 'unavailable', 'error', 'not_applicable', 'pending']);
function diagnosticDetail(value: unknown, nullableText = false): boolean {
  return record(value) && string(value.status) && diagnosticStatuses.has(value.status) && nullableString(value.code)
    && (nullableText ? nullableString(value.message) && nullableString(value.action) : string(value.message) && string(value.action));
}
function quickDiagnostics(value: unknown): value is QuickDiagnostics {
  if (!record(value) || value.workspaceName !== null || !quickTestPlatform(value.platformId)
    || !['workspace', 'platform', 'provider', 'target', 'strict'].every(key => diagnosticDetail(value[key]))
    || !arrayOf(value.prerequisites, item => record(item) && string(item.identifier) && nullableString(item.code)
      && string(item.status) && diagnosticStatuses.has(item.status) && string(item.message) && nullableString(item.action) && arrayOf(item.commands, string))
    || !record(value.commands) || !hasOnlyKeys(value.commands, ['caseCreate', 'caseTest', 'caseTestSuggest', 'prepare'])
    || !Object.values(value.commands).every(item => diagnosticDetail(item))
    || !record(value.checks) || !hasOnlyKeys(value.checks, ['configuration', 'runtime', 'target_configuration', 'target_availability', 'strict_core', 'provider', 'suggestion_analyzer', 'dynamic_agent'])
    || !Object.values(value.checks).every(item => diagnosticDetail(item, true))
    || !string(value.status) || !['ready', 'partial', 'unavailable', 'pending'].includes(value.status)
    || !string(value.checkedAt) || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(value.checkedAt)
    || !Number.isFinite(Date.parse(value.checkedAt))
    || ('targetId' in value && !(value.platformId === 'android' && nullableString(value.targetId)
      || value.platformId === 'ios' && (value.targetId === null || iosUdid(value.targetId))))) return false;
  return true;
}
const iosDiscoveryStates = { booted: true, shutdown: true, connected: true, unavailable: true, unknown: true };
function quickTestChoice(item: unknown, ios: boolean): boolean {
  return record(item) && string(item.id) && string(item.label) && bool(item.selectable) && string(item.status) && readinessStatuses.has(item.status)
    && (item.kind == null || item.kind === 'simulator' || item.kind === 'device')
    && (item.state == null || string(item.state) && Object.hasOwn(iosDiscoveryStates, item.state))
    && (!ios || iosUdid(item.id) && hasNoUnknownKeys(item, ['id', 'label', 'selectable', 'status', 'kind', 'state']));
}
function quickTestContext(value: unknown): value is QuickTestContext {
  if (!record(value) || !quickTestPlatform(value.platform) || !nullableString(value.targetId) || !bool(value.canStart)
    || (value.platform === 'ios' && value.targetId !== null && !iosUdid(value.targetId))
    || !arrayOf(value.choices, item => quickTestChoice(item, value.platform === 'ios'))
    || !arrayOf(value.checks, item => record(item) && string(item.id) && string(item.message) && string(item.action) && string(item.status) && diagnosticStatuses.has(item.status))) return false;
  if (value.diagnostics === null) return true;
  return quickDiagnostics(value.diagnostics) && value.diagnostics.platformId === value.platform
    && (value.diagnostics.targetId === undefined || value.diagnostics.targetId === value.targetId)
    // iOS independently verifies the choice inventory as well as shared preparation readiness.
    && ((value.platform === 'ios' && !value.canStart) || value.canStart === (value.diagnostics.commands.prepare.status === 'ready'));
}
function validateQuickTestContext(value: unknown): QuickTestContext {
  if (!quickTestContext(value)) invalidResponse('quick-test context', 'Invalid choices, checks or context-bound diagnostics.');
  return value;
}
function readinessRecord(value: unknown): boolean {
  return record(value) && string(value.status) && readinessStatuses.has(value.status) && string(value.message) && string(value.action);
}
function timelineEvent(value: unknown): boolean {
  if (!record(value) || !nonNegativeInteger(value.sequence)) return false;
  return (value.time === undefined || nullableString(value.time)) && ['phase', 'stepId', 'label', 'status', 'message', 'level', 'toolCallId'].every((key) => value[key] === undefined || string(value[key]))
    && (value.tool === undefined || nullableString(value.tool))
    && (value.durationMs === undefined || value.durationMs === null || finiteNumber(value.durationMs));
}

export function validateRunSnapshot(value: unknown, path = 'run snapshot'): RunSnapshot {
  if (!activeTask(value) || !record(value)) invalidResponse(path, 'Invalid task identity or discriminants.');
  const source = value.source;
  const activeStep = value.activeStep;
  const mayWithholdGoal = value.workflow === 'quick-test' && value.platform === 'ios' && value.workspaceName === null;
  const validSource = record(source)
    && (source.goal === undefined || string(source.goal))
    && (source.casePath === undefined || string(source.casePath))
    && (source.caseContent === undefined || string(source.caseContent))
    && (source.caseSteps === undefined || arrayOf(source.caseSteps, strictCaseStep))
    && (value.mode === 'explore' ? (string(source.goal) || mayWithholdGoal) && source.casePath === undefined : string(source.casePath) && source.goal === undefined);
  const validActiveStep = activeStep === null || (record(activeStep) && string(activeStep.stepId) && (activeStep.label === undefined || string(activeStep.label)));
  if (!validSource || !string(value.startedAt) || !nullableString(value.completedAt) || !bool(value.cancelRequested)
    || !arrayOf(value.events, timelineEvent) || !validActiveStep || !(value.result === null || record(value.result))
    || !string(value.summary) || !nonNegativeInteger(value.screenshotRevision) || !nonNegativeInteger(value.uiSnapshotRevision)
    || !bool(value.evidenceAvailable) || !bool(value.reportAvailable) || !bool(value.terminal)
    || (value.suggestedCaseName !== undefined && !nullableString(value.suggestedCaseName))
    || (value.recordingDraft !== undefined && value.recordingDraft !== null && !bool(value.recordingDraft))) {
    invalidResponse(path, 'Invalid run snapshot fields.');
  }
  if (value.error !== undefined && value.error !== null && (!record(value.error) || !string(value.error.code) || !string(value.error.message) || !string(value.error.action))) invalidResponse(path, 'Invalid preparation error.');
  return value as unknown as RunSnapshot;
}

function strictCaseStep(value: unknown): boolean {
  if (!record(value) || !string(value.stepId) || !nonNegativeInteger(value.index) || !string(value.authoredActionName) || !string(value.actionName) || !string(value.kind)) return false;
  return ['sourceStepId','stepExecutionId','skipReason','blockedByStep','failureCategory','message','status','aggregateStatus'].every(key => value[key] == null || string(value[key]))
    && (value.evidenceErrors == null || arrayOf(value.evidenceErrors, record))
    && ['attemptIndex','maxAttempts','durationMs'].every(key => value[key] == null || nonNegativeInteger(value[key]))
    && (value.invocationPath == null || arrayOf(value.invocationPath,string))
    && (value.attempts == null || arrayOf(value.attempts, item => record(item) && string(item.stepExecutionId) && string(item.status) && (item.attemptIndex == null || nonNegativeInteger(item.attemptIndex))));
}

function validateBootstrap(value: unknown): BootstrapResponse {
  if (!record(value) || !string(value.apiVersion)
    || !arrayOf(value.platforms, (item) => record(item) && platform(item.id) && string(item.label))
    || (value.quickTestPlatforms !== undefined && !arrayOf(value.quickTestPlatforms, item => record(item) && quickTestPlatform(item.id) && string(item.label)))
    || !bool(value.busy) || !(value.activeTask === null || activeTask(value.activeTask))) invalidResponse('bootstrap', 'Invalid bootstrap fields.');
  return value as unknown as BootstrapResponse;
}
function validateReadiness(value: unknown): ReadinessResponse {
  if (!record(value) || !string(value.workspaceName) || !platform(value.platformId)
    || !readinessRecord(value.workspace) || !readinessRecord(value.platform) || !readinessRecord(value.provider)
    || !readinessRecord(value.target) || !readinessRecord(value.strict)) invalidResponse('readiness', 'Invalid readiness fields.');
  if ((value.platformId === 'macos' || value.platformId === 'android') && (!arrayOf(value.prerequisites, item => record(item) && string(item.identifier)
    && ['ready','unavailable','error','not_applicable'].includes(String(item.status)) && string(item.message)
    && (item.action == null || string(item.action)) && arrayOf(item.commands, item => string(item) && item.length <= 2000))
    || !record(value.commands) || !readinessRecord(value.commands.caseCreate) || !readinessRecord(value.commands.caseTest)
    || !string(value.checkedAt) || !Number.isFinite(Date.parse(value.checkedAt)))) invalidResponse('readiness', 'Invalid environment diagnostics.');
  if (value.platformId === 'android' && !(value.targetId === null || string(value.targetId))) invalidResponse('readiness', 'Invalid Android device binding.');
  return value as unknown as ReadinessResponse;
}
function validateTargets(value: unknown): TargetsResponse {
  const target = (item: unknown) => record(item) && string(item.id) && string(item.label) && string(item.description)
    && string(item.status) && bool(item.selectable) && bool(item.isDefault) && record(item.metadata);
  if (!record(value) || !platform(value.platform) || !string(value.targetLabel) || !arrayOf(value.targets, target)) invalidResponse('targets', 'Invalid target fields.');
  return value as unknown as TargetsResponse;
}
function validateCases(value: unknown): CasesResponse {
  const caseRecord = (item: unknown) => record(item) && string(item.path) && string(item.id) && string(item.name)
    && (item.platform === null || platform(item.platform)) && nonNegativeInteger(item.commandCount) && bool(item.requiresAiAssertion)
    && string(item.validationStatus) && bool(item.selectable) && arrayOf(item.diagnostics, string);
  if (!record(value) || !platform(value.platform) || !arrayOf(value.cases, caseRecord) || !bool(value.truncated)) invalidResponse('cases', 'Invalid case fields.');
  return value as unknown as CasesResponse;
}
function validateStart(value: unknown): StartRunResponse {
  if (!record(value) || !string(value.requestId) || !value.requestId) invalidResponse('start run', 'Missing requestId.');
  return value as unknown as StartRunResponse;
}
function validateUiSnapshot(value: unknown): UiSnapshotResponse {
  if (!record(value) || !nonNegativeInteger(value.revision) || !nullableString(value.timestamp) || !nullableString(value.stepId)
    || !string(value.mimeType) || !string(value.format) || !string(value.content)) invalidResponse('ui snapshot', 'Invalid UI snapshot fields.');
  return value as unknown as UiSnapshotResponse;
}
function validateStepArtifacts(value: unknown): StepArtifactsResponse {
  const artifact = (item: unknown) => record(item) && ['screenshot', 'ui_snapshot'].includes(String(item.kind))
    && string(item.phase) && nullableString(item.timestamp) && string(item.mimeType)
    && (item.format === undefined || string(item.format)) && (item.contentBase64 === undefined || string(item.contentBase64))
    && (item.content === undefined || string(item.content)) && (item.error === undefined || string(item.error))
    && (item.sizeBytes === undefined || nonNegativeInteger(item.sizeBytes))
    && ['artifactId','captureReason','normalizedContent','availability','unavailableReason'].every(key => item[key] == null || string(item[key]))
    && (item.stepExecutionId == null || string(item.stepExecutionId)) && (item.captureOccurrence == null || nonNegativeInteger(item.captureOccurrence))
    && ['redacted','transformed','displayTransformed'].every(key => item[key] == null || bool(item[key]))
    && ['coverage','compaction'].every(key => item[key] == null || record(item[key]))
    && (item.attemptIndex == null || nonNegativeInteger(item.attemptIndex)) && (item.truncated == null || bool(item.truncated))
    && (string(item.error) || (item.kind === 'screenshot' ? string(item.contentBase64) : string(item.content)));
  if (!record(value) || !bool(value.available) || !string(value.stepId) || !arrayOf(value.artifacts, artifact) || !nullableString(value.message)) invalidResponse('step artifacts', 'Invalid step artifact fields.');
  if (value.comparison !== undefined && value.comparison !== null && !reportDiffValid(value.comparison)) invalidResponse('step artifacts', 'Invalid shared snapshot comparison.');
  return value as unknown as StepArtifactsResponse;
}
function validateReplayFrames(value: unknown): ReplayFramesResponse {
  const frame = (item: unknown) => record(item) && nonNegativeInteger(item.index) && (item.timestamp === null || finiteNumber(item.timestamp)) && string(item.mimeType)
    && (item.contentBase64 === undefined || string(item.contentBase64)) && (item.error === undefined || string(item.error))
    && (item.sizeBytes === undefined || nonNegativeInteger(item.sizeBytes)) && (string(item.contentBase64) || string(item.error));
  if (!record(value) || !bool(value.available) || !arrayOf(value.frames, frame) || !nullableString(value.message)) invalidResponse('replay frames', 'Invalid replay frame fields.');
  return value as unknown as ReplayFramesResponse;
}
function validateReplayVideo(value: unknown): ReplayVideoResponse {
  if (!record(value) || !bool(value.available) || !nullableString(value.videoUrl)
    || (value.mimeType !== undefined && !string(value.mimeType)) || (value.sizeBytes !== undefined && !nonNegativeInteger(value.sizeBytes))) invalidResponse('replay video', 'Invalid replay video fields.');
  return value as unknown as ReplayVideoResponse;
}
function validateSaveYaml(value: unknown): SaveYamlResponse {
  if (!record(value) || !hasOnlyKeys(value, ['savedPath', 'message', 'outcome', 'draft']) || !string(value.savedPath) || !value.savedPath || !string(value.message) || !value.message
    || (value.outcome !== undefined && value.outcome !== 'created' && value.outcome !== 'unchanged') || (value.draft !== undefined && !bool(value.draft))) {
    invalidResponse('save yaml', 'Invalid Save yaml response fields.');
  }
  return value as unknown as SaveYamlResponse;
}
function validateConfig(value: unknown): ConfigResponse {
  if (!record(value) || !hasOnlyKeys(value, ['configured', 'provider']) || !bool(value.configured)) invalidResponse('config', 'Invalid configured state.');
  if (!value.configured) {
    if (value.provider !== null) invalidResponse('config', 'Unconfigured state must have a null provider.');
    return value as unknown as ConfigResponse;
  }
  const provider = value.provider;
  if (!record(provider) || !string(provider.type) || !providerTypes.has(provider.type) || !string(provider.modelName) || !provider.modelName) {
    invalidResponse('config', 'Invalid Provider identity.');
  }
  if (provider.type === 'openai' || provider.type === 'deepseek' || provider.type === 'google_gemini') {
    if (!hasOnlyKeys(provider, ['type', 'modelName', 'apiKey']) || !string(provider.apiKey) || !provider.apiKey.trim()) invalidResponse('config', 'Invalid API-key Provider fields.');
  } else if (provider.type === 'kimi') {
    if (!hasOnlyKeys(provider, ['type', 'region', 'modelName', 'apiKey'])
      || !string(provider.region) || !kimiRegions.has(provider.region)
      || !provider.modelName.trim() || !string(provider.apiKey) || !provider.apiKey.trim()) {
      invalidResponse('config', 'Invalid Kimi Provider fields.');
    }
  } else if (provider.type === 'azure_openai') {
    if (!hasOnlyKeys(provider, ['type', 'modelName', 'baseUrl', 'apiKey']) || !string(provider.baseUrl) || !provider.baseUrl
      || !string(provider.apiKey) || !provider.apiKey) invalidResponse('config', 'Invalid Azure Provider fields.');
  } else if (!hasOnlyKeys(provider, ['type', 'modelName', 'sessionStatus']) || provider.sessionStatus !== 'configured') {
    invalidResponse('config', 'Invalid GitHub Provider fields.');
  }
  return value as unknown as ConfigResponse;
}
function validateProviderStatus(value: unknown): ProviderStatusResponse {
  if (!record(value) || !hasNoUnknownKeys(value, ['configured', 'provider', 'modelName', 'sessionStatus', 'authenticated', 'message', 'action'])
    || !bool(value.configured) || !(value.provider === null || (string(value.provider) && providerTypes.has(value.provider)))
    || !nullableString(value.modelName) || !string(value.sessionStatus) || !providerSessionStatuses.has(value.sessionStatus)
    || !bool(value.authenticated) || !string(value.message) || !value.message
    || !(value.action === undefined || string(value.action))
    || value.authenticated !== (value.sessionStatus === 'session_available')
    || (!value.configured && (value.provider !== null || value.modelName !== null || value.sessionStatus !== 'not_configured'))
    || (value.configured && (value.provider === null || !value.modelName || value.sessionStatus === 'not_configured'))) {
    invalidResponse('Provider status', 'Invalid Provider status fields.');
  }
  return value as unknown as ProviderStatusResponse;
}
function validateOpenAIModels(value: unknown): OpenAIModelsResponse {
  const model = (item: unknown) => record(item) && hasOnlyKeys(item, ['id', 'name']) && string(item.id) && Boolean(item.id.trim()) && string(item.name) && Boolean(item.name.trim());
  if (!record(value) || !hasOnlyKeys(value, ['models']) || !arrayOf(value.models, model)) invalidResponse('Provider models', 'Invalid model-list fields.');
  return value as unknown as OpenAIModelsResponse;
}
function validateGithubModels(value: unknown): GitHubModelsResponse {
  const model = (item: unknown) => record(item) && hasOnlyKeys(item, ['id', 'name'])
    && string(item.id) && Boolean(item.id.trim()) && string(item.name) && Boolean(item.name.trim());
  if (!record(value) || !hasOnlyKeys(value, ['modelName', 'sessionStatus', 'models'])
    || !string(value.modelName) || !value.modelName.trim() || value.sessionStatus !== 'session_available'
    || !arrayOf(value.models, model)) {
    invalidResponse('GitHub saved-session models', 'Invalid saved-session model fields.');
  }
  return value as unknown as GitHubModelsResponse;
}
function validateDeviceFlow(value: unknown): GitHubDeviceFlowResponse {
  if (!record(value) || !string(value.authRequestId) || !value.authRequestId || !string(value.status) || !deviceFlowStatuses.has(value.status)
    || !(value.message === undefined || string(value.message))) invalidResponse('GitHub device flow', 'Invalid device-flow identity.');
  const optionalMessage = ['message'];
  if (value.status === 'waiting') {
    if (!hasNoUnknownKeys(value, ['authRequestId', 'status', 'verificationUri', 'userCode', 'expiresAt', 'pollIntervalSeconds', ...optionalMessage])
      || !string(value.verificationUri) || !value.verificationUri || !string(value.userCode) || !value.userCode
      || !string(value.expiresAt) || !value.expiresAt || !finiteNumber(value.pollIntervalSeconds) || value.pollIntervalSeconds <= 0) {
      invalidResponse('GitHub device flow', 'Invalid waiting fields.');
    }
  } else if (value.status === 'loading_models') {
    if (!hasNoUnknownKeys(value, ['authRequestId', 'status', 'expiresAt', 'pollIntervalSeconds', ...optionalMessage])
      || !string(value.expiresAt) || !value.expiresAt || !finiteNumber(value.pollIntervalSeconds) || value.pollIntervalSeconds <= 0) {
      invalidResponse('GitHub device flow', 'Invalid model-loading fields.');
    }
  } else if (value.status === 'ready') {
    const model = (item: unknown) => record(item) && hasOnlyKeys(item, ['id', 'name']) && string(item.id) && Boolean(item.id) && string(item.name) && Boolean(item.name);
    if (!hasNoUnknownKeys(value, ['authRequestId', 'status', 'expiresAt', 'models', ...optionalMessage])
      || !string(value.expiresAt) || !value.expiresAt || !arrayOf(value.models, model)) {
      invalidResponse('GitHub device flow', 'Invalid ready model fields.');
    }
  } else if (value.status === 'model_error') {
    if (!hasOnlyKeys(value, ['authRequestId', 'status', 'expiresAt', 'message']) || !string(value.expiresAt) || !value.expiresAt || !string(value.message) || !value.message) {
      invalidResponse('GitHub device flow', 'Invalid model-error fields.');
    }
  } else if (!hasNoUnknownKeys(value, ['authRequestId', 'status', ...optionalMessage])) {
    invalidResponse('GitHub device flow', 'Invalid terminal fields.');
  }
  return value as unknown as GitHubDeviceFlowResponse;
}
function validateConnectionTest(value: unknown): ConnectionTestResponse {
  if (!record(value) || !hasOnlyKeys(value, ['success', 'provider', 'modelName', 'durationMs']) || value.success !== true || !string(value.provider) || !providerTypes.has(value.provider)
    || !string(value.modelName) || !value.modelName || !finiteNumber(value.durationMs) || value.durationMs < 0) {
    invalidResponse('connection test', 'Invalid connection-test fields.');
  }
  return value as unknown as ConnectionTestResponse;
}

function workspaceTarget(value: unknown, platformId: PlatformId): boolean {
  if (!record(value)) return false;
  if (platformId === 'android') return hasOnlyKeys(value, ['appId']) && string(value.appId) && Boolean(value.appId);
  if (platformId === 'web') return hasOnlyKeys(value, ['browserChannel', 'browserExecutablePath'])
    && string(value.browserChannel) && ['chromium', 'chrome', 'chrome-beta', 'chrome-dev', 'chrome-canary', 'msedge', 'msedge-beta', 'msedge-dev', 'msedge-canary'].includes(value.browserChannel)
    && string(value.browserExecutablePath) && Boolean(value.browserExecutablePath);
  if (platformId === 'windows') {
    return hasOnlyKeys(value, ['appPath', 'launchArgs']) || hasOnlyKeys(value, ['appPath', 'windowTitleRe', 'launchArgs'])
      ? string(value.appPath) && Boolean(value.appPath) && string(value.launchArgs)
        && (value.windowTitleRe === undefined || string(value.windowTitleRe))
      : false;
  }
  const keys = Object.keys(value);
  return keys.every((key) => key === 'bundleId' || key === 'appPath')
    && keys.length > 0
    && (value.bundleId === undefined || string(value.bundleId))
    && (value.appPath === undefined || string(value.appPath))
    && Boolean(value.bundleId || value.appPath);
}

function workspacePlatformStatus(value: unknown, summary: boolean): boolean {
  if (!record(value) || !platform(value.platform) || !string(value.configPath) || !string(value.status) || !string(value.message)) return false;
  if (value.status === 'unavailable') {
    return hasNoUnknownKeys(value, ['platform', 'configPath', 'status', 'message', 'action', 'diagnosticAvailable', 'repairAvailable']) && string(value.action)
      && (value.diagnosticAvailable === undefined || (value.platform === 'macos' && bool(value.diagnosticAvailable)))
      && (value.repairAvailable === undefined || (value.platform === 'macos' && bool(value.repairAvailable)));
  }
  if (value.status !== 'available') return false;
  if (!summary) return hasOnlyKeys(value, ['platform', 'configPath', 'status', 'message']);
  return hasOnlyKeys(value, ['platform', 'configPath', 'status', 'message', 'target', 'env', 'revision'])
    && workspaceTarget(value.target, value.platform)
    && arrayOf(value.env, (item) => record(item) && hasOnlyKeys(item, ['name', 'configured']) && string(item.name) && item.configured === true)
    && string(value.revision) && value.revision.startsWith('sha256:');
}

function workspaceStatus(value: unknown, summary: boolean): value is WorkspaceDetail {
  if (!record(value) || !string(value.name) || !string(value.rootPath) || !string(value.status)
    || !['available', 'partial', 'unavailable'].includes(value.status) || !string(value.message)
    || !arrayOf(value.platforms, (item) => workspacePlatformStatus(item, summary))) return false;
  const keys = value.action === undefined
    ? ['name', 'rootPath', 'status', 'message', 'platforms']
    : ['name', 'rootPath', 'status', 'message', 'action', 'platforms'];
  return hasOnlyKeys(value, keys) && (value.action === undefined || string(value.action));
}

function validateWorkspaceList(value: unknown): WorkspaceListResponse {
  if (!record(value) || !arrayOf(value.workspaces, (item) => workspaceStatus(item, false))) invalidResponse('workspaces', 'Invalid workspace registry fields.');
  return value as unknown as WorkspaceListResponse;
}

function validateWorkspaceDetail(value: unknown): WorkspaceDetail {
  if (!workspaceStatus(value, true)) invalidResponse('workspace detail', 'Invalid workspace summary fields.');
  return value;
}

function validateWorkspaceParentDirectoryPicker(value: unknown): WorkspaceParentDirectoryPickerResponse {
  if (!record(value) || !string(value.status)) {
    invalidResponse('workspace parent directory picker', 'Invalid folder selection response.');
  }
  if (value.status === 'cancelled' && hasOnlyKeys(value, ['status'])) {
    return value as { status: 'cancelled' };
  }
  if (value.status === 'selected' && hasOnlyKeys(value, ['status', 'selectedPath', 'isEmpty']) && string(value.selectedPath) && value.selectedPath && typeof value.isEmpty === 'boolean') {
    return value as { status: 'selected'; selectedPath: string; isEmpty: boolean };
  }
  invalidResponse('workspace parent directory picker', 'Invalid folder selection response.');
}

function validateWorkspacePlatformDetail(value: unknown): WorkspacePlatformDetail {
  if (!record(value) || !hasOnlyKeys(value, ['name', 'rootPath', 'configPath', 'platform', 'target', 'env', 'revision'])
    || !string(value.name) || !string(value.rootPath) || !string(value.configPath) || !platform(value.platform)
    || !workspaceTarget(value.target, value.platform)
    || !record(value.env) || !Object.entries(value.env).every(([name, secret]) => Boolean(name) && string(secret))
    || !string(value.revision) || !value.revision.startsWith('sha256:')) {
    invalidResponse('workspace platform detail', 'Invalid workspace platform configuration fields.');
  }
  return value as unknown as WorkspacePlatformDetail;
}

function validateWorkspacePlatformMutation(value: unknown): WorkspacePlatformMutationResponse {
  if (!record(value) || !hasOnlyKeys(value, ['workspace', 'platform']) || !workspaceStatus(value.workspace, true)) {
    invalidResponse('workspace platform mutation', 'Invalid workspace platform mutation fields.');
  }
  return { workspace: value.workspace, platform: validateWorkspacePlatformDetail(value.platform) };
}

function validateWorkspaceEntries(value: unknown): WorkspaceEntriesResponse {
  const entry = (item: unknown) => record(item) && string(item.path) && string(item.name)
    && (item.kind === 'directory' || item.kind === 'file')
    && (item.size === null || nonNegativeInteger(item.size)) && string(item.modifiedTime);
  if (!record(value) || !string(value.path) || !arrayOf(value.entries, entry) || !bool(value.truncated)) {
    invalidResponse('workspace entries', 'Invalid workspace directory fields.');
  }
  return value as unknown as WorkspaceEntriesResponse;
}

function validateWorkspaceFile(value: unknown): WorkspaceFileResponse {
  if (!record(value) || !string(value.path) || !string(value.name) || !string(value.mediaType)
    || (value.presentation !== 'markdown' && value.presentation !== 'code')
    || !nonNegativeInteger(value.size) || !nonNegativeInteger(value.lineCount)
    || !string(value.modifiedTime) || !string(value.content)) {
    invalidResponse('workspace file', 'Invalid workspace file fields.');
  }
  return value as unknown as WorkspaceFileResponse;
}

function validateQuickTestNameSuggestion(value: unknown): QuickTestNameSuggestionResponse {
  if (!record(value) || !bool(value.suggested) || !string(value.module) || !string(value.slug) || !string(value.path)
    || (value.title !== undefined && value.title !== null && !string(value.title))
    || (value.reason !== undefined && !string(value.reason))) {
    invalidResponse('quick test name suggestion', 'Invalid Case naming suggestion fields.');
  }
  return value as unknown as QuickTestNameSuggestionResponse;
}

function validateQuickTestSaveCase(value: unknown): QuickTestSaveCaseResponse {
  if (!record(value) || (value.status !== 'created' && value.status !== 'unchanged')
    || !string(value.path) || !string(value.module) || !string(value.slug) || !quickTestPlatform(value.platform)
    || !bool(value.projectConfigUpdated) || !string(value.message)) {
    invalidResponse('quick test save case', 'Invalid Save Case response fields.');
  }
  return value as unknown as QuickTestSaveCaseResponse;
}

function validateQuickTestCases(value: unknown): QuickTestCasesResponse {
  const projectCase = (item: unknown) => record(item) && string(item.path)
    && (item.platform === null || quickTestPlatform(item.platform))
    && string(item.module) && string(item.slug) && string(item.name)
    && nullableString(item.description) && nullableString(item.appId)
    && nonNegativeInteger(item.commandCount) && bool(item.requiresAiAssertion)
    && (item.validationStatus === 'validated' || item.validationStatus === 'invalid')
    && bool(item.selectable) && arrayOf(item.diagnostics, string)
    && nullableString(item.yamlPreview);
  const group = (item: unknown) => record(item) && string(item.platform) && string(item.module) && arrayOf(item.cases, projectCase);
  if (!record(value) || !string(value.root) || !arrayOf(value.cases, projectCase) || !arrayOf(value.groups, group) || !bool(value.truncated)) {
    invalidResponse('quick test cases', 'Invalid Quick Test cases fields.');
  }
  return value as unknown as QuickTestCasesResponse;
}

async function jsonRequest<T>(path: string, validate: (value: unknown) => T, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...init?.headers },
  });
  if (!response.ok) throw await responseError(response);
  const value: unknown = await response.json().catch(() => invalidResponse(path, 'Response body is not JSON.'));
  return validate(value);
}

export function toApiError(error: unknown): ApiErrorBody {
  if (error instanceof ControlPlaneApiError) return error.body;
  if (error instanceof DOMException && error.name === 'AbortError') {
    return { code: 'aborted', message: 'Request cancelled.', action: 'Retry if needed.' };
  }
  return {
    code: 'network_error',
    message: error instanceof Error ? error.message : 'The Control Plane request failed.',
    action: 'Check the local server and retry.',
  };
}

export const controlPlaneClient = {
  history: (workspaceName: string, filters: Record<string, string> = {}, signal?: AbortSignal) => {
    const query = new URLSearchParams({ workspace: workspaceName });
    for (const [key, value] of Object.entries(filters)) if (value) query.set(key, value);
    return jsonRequest(`/history?${query}`, validateHistory, { signal }).then(value => { if (value.workspace !== workspaceName) invalidResponse('history', 'Mismatched Workspace.'); return value; });
  },
  runReport: (workspaceName: string, platformId: QuickTestPlatformId, runId: string, baselineRunId?: string, signal?: AbortSignal, relatedRunIds: string[] = []) => {
    const query = new URLSearchParams({ workspace: workspaceName });
    if (baselineRunId) query.set('baselineRunId', baselineRunId);
    relatedRunIds.forEach(id => query.append('relatedRunId', id));
    return jsonRequest(`/history/${encodeURIComponent(platformId)}/${encodeURIComponent(runId)}?${query}`, validateRunReport, { signal }).then(value => { if (value.workspace !== workspaceName || value.platform !== platformId || value.run_id !== runId) invalidResponse('report', 'Mismatched requested Run.'); return value; });
  },
  exportReport: (workspaceName: string, platformId: PlatformId, runId: string, format: ReportFormat, baselineRunId?: string, signal?: AbortSignal, relatedRunIds: string[] = []) => jsonRequest(`/history/${encodeURIComponent(platformId)}/${encodeURIComponent(runId)}/exports`, validateReportExport, { method: 'POST', body: JSON.stringify({ workspaceName, format, ...(baselineRunId ? { baselineRunId } : {}), ...(relatedRunIds.length ? { relatedRunIds } : {}) }), signal }).then(value => {
    if (value.run_id !== runId || value.platform !== platformId || value.format !== format) invalidResponse('export', 'Mismatched export identity.');
    for (const file of value.files) {
      const expected = `${API_BASE}/history/${encodeURIComponent(platformId)}/${encodeURIComponent(runId)}/exports/${encodeURIComponent(value.export_id)}/files/${encodeURIComponent(file.file_id)}`;
      const url = new URL(file.download_url, window.location.origin);
      if (!file.download_url.startsWith('/') || url.origin !== window.location.origin || url.pathname !== expected || url.searchParams.getAll('workspace').length !== 1 || url.searchParams.get('workspace') !== workspaceName || [...url.searchParams.keys()].some(key => key !== 'workspace') || url.hash) invalidResponse('export', 'Download mapping escapes requested scope.');
    }
    return value;
  }),
  historyArtifactUrl: (workspaceName: string, platformId: QuickTestPlatformId, runId: string, artifactId: string) => `${API_BASE}/history/${encodeURIComponent(platformId)}/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(artifactId)}?workspace=${encodeURIComponent(workspaceName)}`,
  historyArtifactImage: async (workspaceName: string, platformId: QuickTestPlatformId, runId: string, artifactId: string, signal?: AbortSignal) => {
    const response = await fetch(controlPlaneClient.historyArtifactUrl(workspaceName, platformId, runId, artifactId), { signal });
    if (!response.ok) throw await responseError(response);
    const mime = response.headers.get('Content-Type')?.split(';')[0];
    if (!mime || !['image/png','image/jpeg','image/webp'].includes(mime)) invalidResponse('artifact image', 'Unsupported image content type.');
    const length = Number(response.headers.get('Content-Length'));
    if (!Number.isFinite(length) || length <= 0 || length > 16 * 1024 * 1024) invalidResponse('artifact image', 'Image exceeds the display limit.');
    const blob = await response.blob();
    if (!blob.size || blob.size > 16 * 1024 * 1024) invalidResponse('artifact image', 'Image exceeds the display limit.');
    return blob;
  },
  historyArtifactText: async (workspaceName: string, platformId: QuickTestPlatformId, runId: string, artifactId: string, signal?: AbortSignal) => {
    const response = await fetch(controlPlaneClient.historyArtifactUrl(workspaceName, platformId, runId, artifactId), { signal });
    if (!response.ok) throw await responseError(response);
    const length = Number(response.headers.get('Content-Length'));
    if (!Number.isFinite(length) || length > 512 * 1024) throw new Error('This artifact exceeds the 512 KiB display limit. Download the original artifact to inspect it.');
    return response.text();
  },
  bootstrap: (signal?: AbortSignal) => jsonRequest('/bootstrap', validateBootstrap, { signal }),
  quickTestContext: (platform: QuickTestPlatformId, targetId?: string, signal?: AbortSignal, sandbox?: 'wsb') => {
    const params = new URLSearchParams({ platform });
    if ((platform === 'android' || platform === 'ios' || platform === 'web') && targetId) params.set('targetId', targetId);
    if (platform === 'windows' && sandbox) params.set('sandbox', sandbox);
    return jsonRequest(`/quick-test/context?${params}`, validateQuickTestContext, { signal });
  },
  startQuickTest: (payload: QuickTestPayload) => jsonRequest('/quick-test/runs', validateStart, { method: 'POST', body: JSON.stringify(payload) }),
  suggestQuickTestCaseName: (payload: { runId?: string; requestId?: string }, signal?: AbortSignal) =>
    jsonRequest('/quick-test/name-suggestion', validateQuickTestNameSuggestion, { method: 'POST', body: JSON.stringify(payload), signal }),
  saveQuickTestCase: (payload: QuickTestSaveCasePayload, signal?: AbortSignal) =>
    jsonRequest('/quick-test/save-case', validateQuickTestSaveCase, { method: 'POST', body: JSON.stringify(payload), signal }),
  quickTestCases: (platform?: QuickTestPlatformId, signal?: AbortSignal) => {
    const query = platform ? `?platform=${encodeURIComponent(platform)}` : '';
    return jsonRequest(`/quick-test/cases${query}`, validateQuickTestCases, { signal });
  },
  replayQuickTestCase: (payload: QuickTestReplayPayload, signal?: AbortSignal) =>
    jsonRequest('/quick-test/replay', validateStart, { method: 'POST', body: JSON.stringify(payload), signal }),
  replayQuickTestBatch: (payload: QuickTestReplayBatchPayload, signal?: AbortSignal) =>
    jsonRequest('/quick-test/replay-batch', validateQuickTestReplayBatch, { method: 'POST', body: JSON.stringify(payload), signal }),
  getQuickTestReplayBatch: (batchId: string, signal?: AbortSignal) =>
    jsonRequest(`/quick-test/replay-batch/${encodeURIComponent(batchId)}`, validateQuickTestReplayBatch, { signal }),
  cancelQuickTestReplayBatch: (batchId: string, signal?: AbortSignal) =>
    jsonRequest(`/quick-test/replay-batch/${encodeURIComponent(batchId)}/cancel`, validateQuickTestReplayBatch, { method: 'POST', signal }),
  readiness: (workspaceName: string, platform: PlatformId, signal?: AbortSignal, targetId?: string | null) =>
    platform === 'android' ? jsonRequest('/readiness', validateReadiness, { method: 'POST', body: JSON.stringify({workspaceName, platform, targetId: targetId || null}), signal })
      : jsonRequest(`/readiness?workspace=${encodeURIComponent(workspaceName)}&platform=${encodeURIComponent(platform)}`, validateReadiness, { signal }),
  targets: (workspaceName: string, platform: PlatformId, signal?: AbortSignal) =>
    jsonRequest(`/targets?workspace=${encodeURIComponent(workspaceName)}&platform=${encodeURIComponent(platform)}`, validateTargets, { signal }),
  cases: (workspaceName: string, platform: PlatformId, signal?: AbortSignal) =>
    jsonRequest(`/cases?workspace=${encodeURIComponent(workspaceName)}&platform=${encodeURIComponent(platform)}`, validateCases, { signal }),
  startRun: (payload: StartRunPayload) => jsonRequest('/runs', validateStart, { method: 'POST', body: JSON.stringify(payload) }),
  cancelRun: (requestId: string) => jsonRequest(`/runs/${encodeURIComponent(requestId)}/cancel`, (value) => validateRunSnapshot(value, 'cancel run'), { method: 'POST' }),
  runSnapshot: (requestId: string, signal?: AbortSignal) => jsonRequest(`/runs/${encodeURIComponent(requestId)}`, validateRunSnapshot, { signal }),
  streamUrl: (requestId: string, afterSequence: number) =>
    `${API_BASE}/runs/${encodeURIComponent(requestId)}/stream?afterSequence=${afterSequence}`,
  screenUrl: (requestId: string, revision: number) =>
    `${API_BASE}/runs/${encodeURIComponent(requestId)}/screen?revision=${revision}`,
  screen: async (requestId: string, revision: number, signal?: AbortSignal) => {
    const response = await fetch(`${API_BASE}/runs/${encodeURIComponent(requestId)}/screen?revision=${revision}`, { signal });
    if (!response.ok) throw await responseError(response);
    const mimeType = response.headers.get('Content-Type');
    if (!mimeType?.startsWith('image/')) invalidResponse('screen', 'Screenshot content type is not an image.');
    const blob = await response.blob();
    if (!blob.size) invalidResponse('screen', 'Screenshot body is empty.');
    return blob;
  },
  uiSnapshot: (requestId: string, signal?: AbortSignal) =>
    jsonRequest(`/runs/${encodeURIComponent(requestId)}/ui-snapshot`, validateUiSnapshot, { signal }),
  stepArtifacts: (requestId: string, stepId: string, signal?: AbortSignal) =>
    jsonRequest(`/runs/${encodeURIComponent(requestId)}/step-artifacts/${encodeURIComponent(stepId)}`, validateStepArtifacts, { signal }),
  replayFrames: (requestId: string, signal?: AbortSignal) =>
    jsonRequest(`/runs/${encodeURIComponent(requestId)}/replay`, validateReplayFrames, { signal }),
  replayVideo: (requestId: string, signal?: AbortSignal) =>
    jsonRequest(`/runs/${encodeURIComponent(requestId)}/replay-video`, validateReplayVideo, { signal }),
  uploadReplayVideo: (requestId: string, mimeType: string, videoBase64: string, signal?: AbortSignal) =>
    jsonRequest(`/runs/${encodeURIComponent(requestId)}/replay-video`, validateReplayVideo, { method: 'POST', body: JSON.stringify({ mimeType, videoBase64 }), signal }),
  saveYaml: (requestId: string, payload: SaveYamlPayload, signal?: AbortSignal) =>
    jsonRequest(`/runs/${encodeURIComponent(requestId)}/save-yaml`, validateSaveYaml, { method: 'POST', body: JSON.stringify(payload), signal }),
  config: (signal?: AbortSignal) => jsonRequest('/config', validateConfig, { signal }),
  configStatus: (signal?: AbortSignal) => jsonRequest('/config/status', validateProviderStatus, { signal }),
  openaiModels: (apiKey: string, signal?: AbortSignal) =>
    jsonRequest('/config/openai/models', validateOpenAIModels, { method: 'POST', body: JSON.stringify({ apiKey }), signal }),
  deepseekModels: (apiKey: string, signal?: AbortSignal) =>
    jsonRequest('/config/deepseek/models', validateOpenAIModels, { method: 'POST', body: JSON.stringify({ apiKey }), signal }),
  googleGeminiModels: (apiKey: string, signal?: AbortSignal) =>
    jsonRequest('/config/google-gemini/models', validateOpenAIModels, { method: 'POST', body: JSON.stringify({ apiKey }), signal }),
  kimiModels: (payload: KimiModelsPayload, signal?: AbortSignal) =>
    jsonRequest('/config/kimi/models', validateOpenAIModels, { method: 'POST', body: JSON.stringify(payload), signal }),
  saveGoogleGeminiConfig: (payload: GoogleGeminiConfigPayload, signal?: AbortSignal) =>
    jsonRequest('/config/google-gemini', validateConfig, { method: 'PUT', body: JSON.stringify(payload), signal }),
  saveKimiConfig: (payload: KimiConfigPayload, signal?: AbortSignal) =>
    jsonRequest('/config/kimi', validateConfig, { method: 'PUT', body: JSON.stringify(payload), signal }),
  saveOpenAIConfig: (payload: OpenAIConfigPayload, signal?: AbortSignal) =>
    jsonRequest('/config/openai', validateConfig, { method: 'PUT', body: JSON.stringify(payload), signal }),
  saveDeepSeekConfig: (payload: DeepSeekConfigPayload, signal?: AbortSignal) =>
    jsonRequest('/config/deepseek', validateConfig, { method: 'PUT', body: JSON.stringify(payload), signal }),
  saveAzureConfig: (payload: AzureConfigPayload, signal?: AbortSignal) =>
    jsonRequest('/config/azure', validateConfig, { method: 'PUT', body: JSON.stringify(payload), signal }),
  githubModels: (signal?: AbortSignal) =>
    jsonRequest('/config/github/models', validateGithubModels, { method: 'POST', body: '{}', signal }),
  updateGithubModel: (modelName: string, signal?: AbortSignal) =>
    jsonRequest('/config/github/model', validateConfig, { method: 'PUT', body: JSON.stringify({ modelName }), signal }),
  startGithubDeviceFlow: (signal?: AbortSignal) =>
    jsonRequest('/config/github/device-flow', validateDeviceFlow, { method: 'POST', signal }),
  githubDeviceFlow: (authRequestId: string, signal?: AbortSignal) =>
    jsonRequest(`/config/github/device-flow/${encodeURIComponent(authRequestId)}`, validateDeviceFlow, { signal }),
  retryGithubModels: (authRequestId: string, signal?: AbortSignal) =>
    jsonRequest(`/config/github/device-flow/${encodeURIComponent(authRequestId)}/models`, validateDeviceFlow, { method: 'POST', signal }),
  saveGithubModel: (authRequestId: string, modelName: string, signal?: AbortSignal) =>
    jsonRequest(`/config/github/device-flow/${encodeURIComponent(authRequestId)}`, validateConfig, { method: 'PUT', body: JSON.stringify({ modelName }), signal }),
  cancelGithubDeviceFlow: (authRequestId: string, signal?: AbortSignal) =>
    jsonRequest(`/config/github/device-flow/${encodeURIComponent(authRequestId)}`, validateDeviceFlow, { method: 'DELETE', signal }),
  testConnection: (signal?: AbortSignal) =>
    jsonRequest('/config/test-connection', validateConnectionTest, { method: 'POST', signal }),
  workspaces: (signal?: AbortSignal) => jsonRequest('/workspaces', validateWorkspaceList, { signal }),
  workspace: (name: string, signal?: AbortSignal) =>
    jsonRequest(`/workspaces/${encodeURIComponent(name)}`, validateWorkspaceDetail, { signal }),
  workspacePlatform: (name: string, platformId: PlatformId, signal?: AbortSignal) =>
    jsonRequest(`/workspaces/${encodeURIComponent(name)}/platforms/${encodeURIComponent(platformId)}`, validateWorkspacePlatformDetail, { signal }),
  pickWorkspaceParentDirectory: () =>
    jsonRequest('/workspaces/pick-parent-directory', validateWorkspaceParentDirectoryPicker, { method: 'POST', body: '{}' }),
  createWorkspace: (payload: CreateWorkspacePayload, signal?: AbortSignal) =>
    jsonRequest('/workspaces', validateWorkspaceDetail, { method: 'POST', body: JSON.stringify(payload), signal }),
  addWorkspacePlatform: (name: string, payload: AddWorkspacePlatformPayload, signal?: AbortSignal) =>
    jsonRequest(`/workspaces/${encodeURIComponent(name)}/platforms`, validateWorkspacePlatformMutation, { method: 'POST', body: JSON.stringify(payload), signal }),
  updateWorkspacePlatform: (name: string, platformId: PlatformId, payload: UpdateWorkspacePlatformPayload, signal?: AbortSignal) =>
    jsonRequest(`/workspaces/${encodeURIComponent(name)}/platforms/${encodeURIComponent(platformId)}`, validateWorkspacePlatformMutation, { method: 'PUT', body: JSON.stringify(payload), signal }),
  workspaceEntries: (name: string, path: string, signal?: AbortSignal) =>
    jsonRequest(`/workspaces/${encodeURIComponent(name)}/entries?path=${encodeURIComponent(path)}`, validateWorkspaceEntries, { signal }),
  workspaceFile: (name: string, path: string, signal?: AbortSignal) =>
    jsonRequest(`/workspaces/${encodeURIComponent(name)}/file?path=${encodeURIComponent(path)}`, validateWorkspaceFile, { signal }),
};

export type ControlPlaneClient = typeof controlPlaneClient;
