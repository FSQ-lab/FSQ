import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { EntryApp } from '../../app/EntryApp';

function jsonResponse(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  url: string;
  listeners = new Map<string, ((event: MessageEvent) => void)[]>();
  onerror: (() => void) | null = null;
  constructor(url: string) {
    this.url = url;
    FakeEventSource.instances.push(this);
  }
  addEventListener(type: string, listener: (event: MessageEvent) => void) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }
  emit(type: string, data: unknown) {
    const event = new MessageEvent(type, { data: JSON.stringify(data) });
    for (const listener of this.listeners.get(type) ?? []) listener(event);
  }
  close() {}
}
function detail(status: string, message: string) {
  return { status, code: null, message, action: '' };
}

function windowsContext(ready = true) {
  const st = ready ? 'ready' : 'unavailable';
  return {
    platform: 'windows',
    targetId: null,
    choices: [],
    checks: [],
    diagnostics: {
      workspaceName: null,
      platformId: 'windows',
      status: st,
      checkedAt: '2026-12-01T00:00:00Z',
      workspace: detail('not_applicable', 'No workspace needed'),
      platform: detail(st, 'Windows ready'),
      provider: detail('ready', 'Provider ready'),
      target: detail(st, 'Desktop ready'),
      strict: detail(st, 'Strict ready'),
      checks: {
        configuration: detail(st, 'Windows ready'),
        runtime: detail(st, 'WinAppDriver ready'),
        target_configuration: detail(st, 'Target ready'),
        target_availability: detail(st, 'Desktop ready'),
        strict_core: detail(st, 'Strict ready'),
        provider: detail('ready', 'Provider ready'),
        suggestion_analyzer: detail('ready', 'Suggestion ready'),
        dynamic_agent: detail('ready', 'Agent ready'),
      },
      prerequisites: [],
      commands: {
        prepare: detail(st, 'Ready'),
        caseCreate: detail(st, 'Ready'),
        caseTest: detail(st, 'Ready'),
        caseTestSuggest: detail(st, 'Ready'),
      },
    },
    canStart: ready,
  };
}

function passingExploreSnapshot(requestId: string) {
  return {
    requestId,
    runId: 'run-explore-1',
    workspaceName: 'quick-test-ws',
    platform: 'windows',
    targetId: null,
    application: 'msedge.exe',
    platformRevision: null,
    mode: 'explore',
    workflow: 'quick-test',
    status: 'success',
    terminal: true,
    startedAt: '2026-12-01T00:00:00Z',
    completedAt: '2026-12-01T00:00:24Z',
    cancelRequested: false,
    source: {
      goal: 'Open Edge Canary and check settings',
      app: 'edge-canary',
      sandbox: 'wsb',
    },
    activeStep: null,
    summary: 'Passed',
    events: [],
    screenshotRevision: 0,
    uiSnapshotRevision: 0,
    evidenceAvailable: false,
    reportAvailable: true,
    recordingDraft: false,
    result: {
      status: 'success',
      durationMs: 24300,
      hasRecordedCase: true,
      recordedYaml: 'schemaVersion: fsq.ai-test/v1\nname: edge_canary\nplatform: windows\nappId: msedge.exe\n---\n- waitMs: 10\n',
    },
    error: null,
  };
}

function passingReplaySnapshot(requestId: string) {
  return {
    requestId,
    runId: 'run-replay-1',
    workspaceName: 'quick-test-ws',
    platform: 'windows',
    targetId: null,
    application: 'msedge.exe',
    platformRevision: null,
    mode: 'strict',
    workflow: 'quick-test',
    status: 'success',
    terminal: true,
    startedAt: '2026-12-01T00:01:00Z',
    completedAt: '2026-12-01T00:01:06Z',
    cancelRequested: false,
    source: {
      casePath: 'fsq-tests/windows/browser/edge-canary-settings.fsq.yaml',
      caseYaml: 'schemaVersion: fsq.ai-test/v1\nname: edge_canary\nplatform: windows\nappId: msedge.exe\n---\n- waitMs: 10\n',
      baselineRunId: 'run-explore-1',
      baselineDurationMs: 24300,
    },
    activeStep: null,
    summary: 'Passed replay',
    events: [],
    screenshotRevision: 0,
    uiSnapshotRevision: 0,
    evidenceAvailable: false,
    reportAvailable: true,
    result: {
      status: 'success',
      durationMs: 6800,
      baselineDurationMs: 24300,
      baselineRunId: 'run-explore-1',
      caseYaml: 'schemaVersion: fsq.ai-test/v1\nname: edge_canary\nplatform: windows\nappId: msedge.exe\n---\n- waitMs: 10\n',
    },
    error: null,
  };
}

afterEach(() => {
  cleanup();
  FakeEventSource.instances = [];
  window.localStorage.clear();
  window.location.hash = '';
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('Quick Test Slice 4 UI', () => {
  it('supports 3-item navigation, Windows presets + WSB, Advanced preview, Case YAML tab, Save Case modal, and Replay comparison bar', async () => {
    window.location.hash = '#quick-test';
    const fetchCalls: { url: string; method: string; body?: unknown }[] = [];
    let saveAttempt = 0;

    vi.stubGlobal('EventSource', FakeEventSource);
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
      fetchCalls.push({ url, method, body });

      if (url.endsWith('/api/control-plane/bootstrap')) {
        return jsonResponse({
          apiVersion: '1.0',
          platforms: [
            { id: 'windows', label: 'Windows' },
            { id: 'macos', label: 'macOS' },
          ],
          quickTestPlatforms: [
            { id: 'windows', label: 'Windows' },
            { id: 'macos', label: 'macOS' },
          ],
          busy: false,
          activeTask: null,
        });
      }
      if (url.includes('/api/control-plane/quick-test/context')) {
        return jsonResponse(windowsContext(true));
      }
      if (url.endsWith('/api/control-plane/quick-test/runs') && method === 'POST') {
        return jsonResponse({ requestId: 'req-explore-1' }, 202);
      }
      if (url.endsWith('/api/control-plane/quick-test/name-suggestion') && method === 'POST') {
        return jsonResponse({
          suggested: true,
          module: 'browser',
          slug: 'edge-canary-settings',
          path: 'fsq-tests/windows/browser/edge-canary-settings.fsq.yaml',
        });
      }
      if (url.endsWith('/api/control-plane/quick-test/save-case') && method === 'POST') {
        saveAttempt += 1;
        if (saveAttempt === 1) {
          return jsonResponse({
            code: 'case_publication_conflict',
            message: 'Case file already exists with different contents.',
            action: 'Choose another case name or module.',
          }, 409);
        }
        return jsonResponse({
          status: 'created',
          path: 'fsq-tests/windows/browser/edge-canary-settings.fsq.yaml',
          module: 'browser',
          slug: 'edge-canary-settings',
          platform: 'windows',
          projectConfigUpdated: Boolean(body?.updateProjectConfig),
          message: 'Saved Case successfully.',
        }, 201);
      }
      if (url.endsWith('/api/control-plane/quick-test/replay') && method === 'POST') {
        return jsonResponse({ requestId: 'req-replay-1' }, 202);
      }
      if (url.includes('/api/control-plane/quick-test/cases')) {
        return jsonResponse({
          root: 'fsq-tests',
          truncated: false,
          cases: [
            {
              path: 'fsq-tests/windows/browser/edge-canary-settings.fsq.yaml',
              platform: 'windows',
              module: 'browser',
              slug: 'edge-canary-settings',
              name: 'edge_canary',
              description: null,
              appId: 'msedge.exe',
              commandCount: 1,
              requiresAiAssertion: false,
              validationStatus: 'validated',
              selectable: true,
              diagnostics: [],
              yamlPreview: 'schemaVersion: fsq.ai-test/v1\nname: edge_canary\nplatform: windows\n',
            },
          ],
          groups: [
            {
              platform: 'windows',
              module: 'browser',
              cases: [
                {
                  path: 'fsq-tests/windows/browser/edge-canary-settings.fsq.yaml',
                  platform: 'windows',
                  module: 'browser',
                  slug: 'edge-canary-settings',
                  name: 'edge_canary',
                  description: null,
                  appId: 'msedge.exe',
                  commandCount: 1,
                  requiresAiAssertion: false,
                  validationStatus: 'validated',
                  selectable: true,
                  diagnostics: [],
                  yamlPreview: 'schemaVersion: fsq.ai-test/v1\nname: edge_canary\nplatform: windows\n',
                },
              ],
            },
          ],
        });
      }
      if (url.includes('/api/control-plane/runs/req-explore-1')) {
        return jsonResponse(passingExploreSnapshot('req-explore-1'));
      }
      if (url.includes('/api/control-plane/runs/req-replay-1')) {
        return jsonResponse(passingReplaySnapshot('req-replay-1'));
      }
      return jsonResponse({}, 404);
    }));

    render(<EntryApp />);

    // 3 sidebar nav items: Quick Test, Cases, Settings
    const navButtons = await screen.findAllByRole('button', { name: /^(Quick Test|Cases|Settings)$/ });
    expect(navButtons.map(btn => btn.textContent?.trim())).toEqual(['Quick Test', 'Cases', 'Settings']);
    expect(navButtons[0].getAttribute('aria-current')).toBe('page');

    // Select Windows platform -> Windows target preset & WSB checkbox appear
    const platformSelect = await screen.findByLabelText('Platform');
    fireEvent.change(platformSelect, { target: { value: 'windows' } });

    const presetSelect = await screen.findByLabelText('Target preset');
    fireEvent.change(presetSelect, { target: { value: 'edge-canary' } });

    const wsbCheckbox = await screen.findByLabelText(/Run inside Windows Sandbox/i);
    await waitFor(() => expect((wsbCheckbox as HTMLInputElement).disabled).toBe(false));
    fireEvent.click(wsbCheckbox);

    const goalBox = screen.getByLabelText('What do you want to test?');
    fireEvent.change(goalBox, { target: { value: 'Open Edge Canary and check settings' } });

    // Advanced Spec & CLI Preview
    fireEvent.click(screen.getByRole('button', { name: /Advanced: Spec & CLI Preview/i }));
    expect(await screen.findByText(/fsq quick-test run --platform windows --app edge-canary --sandbox wsb/i)).toBeTruthy();

    // Start Quick Test
    const startBtn = screen.getByRole('button', { name: 'Start Quick Test' });
    await waitFor(() => expect((startBtn as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(startBtn);

    await waitFor(() => expect(FakeEventSource.instances.length).toBe(1));
    const startCall = fetchCalls.find(call => call.url.endsWith('/api/control-plane/quick-test/runs'));
    expect(startCall?.body).toEqual({
      platform: 'windows',
      goal: 'Open Edge Canary and check settings',
      app: 'edge-canary',
      sandbox: 'wsb',
    });

    // Emit passing snapshot
    FakeEventSource.instances[0].emit('snapshot', passingExploreSnapshot('req-explore-1'));

    // Case YAML tab is present and renders recorded YAML
    const caseYamlTab = await screen.findByRole('tab', { name: 'Case YAML' });
    fireEvent.click(caseYamlTab);
    expect(await screen.findByText(/schemaVersion: fsq\.ai-test\/v1/i)).toBeTruthy();
    // Open Save Case modal -> prefills LLM suggestion -> handles 409 conflict inline -> retry succeeds
    const saveCaseBtn = await screen.findByRole('button', { name: 'Save Case' });
    fireEvent.click(saveCaseBtn);

    const moduleInput = await screen.findByLabelText('Module');
    const slugInput = await screen.findByLabelText('Case name');
    await waitFor(() => {
      expect((moduleInput as HTMLInputElement).value).toBe('browser');
      expect((slugInput as HTMLInputElement).value).toBe('edge-canary-settings');
    });

    const fsqYamlCheckbox = screen.getByLabelText(/Save target & sandbox defaults to fsq.yaml/i) as HTMLInputElement;
    expect(fsqYamlCheckbox.checked).toBe(false);
    fireEvent.click(fsqYamlCheckbox);

    const modalSaveBtn = screen.getAllByRole('button', { name: 'Save Case' })[1];
    fireEvent.click(modalSaveBtn);

    // 409 conflict shown inline and form inputs preserved
    expect(await screen.findByText(/Case file already exists with different contents/i)).toBeTruthy();
    expect((moduleInput as HTMLInputElement).value).toBe('browser');
    expect((slugInput as HTMLInputElement).value).toBe('edge-canary-settings');

    // Retry save -> succeeds and closes modal
    fireEvent.click(modalSaveBtn);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(await screen.findByText(/Saved Case successfully/i)).toBeTruthy();

    // Trigger Replay Case -> emits strict replay snapshot -> comparison bar renders
    const replayBtn = screen.getAllByRole('button', { name: 'Replay Case' })[0];
    fireEvent.click(replayBtn);

    await waitFor(() => expect(FakeEventSource.instances.length).toBe(2));
    FakeEventSource.instances[1].emit('snapshot', passingReplaySnapshot('req-replay-1'));

    const comparisonBar = await screen.findByLabelText('Explore to Strict Replay timing comparison');
    expect(comparisonBar.textContent).toContain('24.3s');
    expect(comparisonBar.textContent).toContain('6.8s');

    // Navigate to Cases view and verify zero-Workspace Case list & YAML preview
    fireEvent.click(screen.getByRole('button', { name: 'Cases' }));
    expect(await screen.findByText('Project Cases')).toBeTruthy();
    expect(await screen.findByLabelText('Saved Case YAML')).toBeTruthy();
  });
});
