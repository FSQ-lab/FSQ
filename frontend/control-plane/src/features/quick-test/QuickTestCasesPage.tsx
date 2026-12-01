import { useCallback, useEffect, useState } from 'react';
import { FileCode2, Play, RefreshCw } from 'lucide-react';
import { controlPlaneClient, toApiError } from '../../api/controlPlaneClient';
import type {
  ApiErrorBody,
  QuickTestCasesResponse,
  QuickTestPlatformId,
  QuickTestProjectCase,
  QuickTestReplayPayload,
} from '../../api/types';

interface QuickTestCasesPageProps {
  active: boolean;
  onReplayCase: (payload: QuickTestReplayPayload) => Promise<void> | void;
  onNewQuickTest: () => void;
}

const PLATFORM_FILTERS: readonly { id: '' | QuickTestPlatformId; label: string }[] = [
  { id: '', label: 'All platforms' },
  { id: 'windows', label: 'Windows' },
  { id: 'macos', label: 'macOS' },
  { id: 'android', label: 'Android' },
  { id: 'ios', label: 'iOS' },
  { id: 'web', label: 'Web' },
];

export function QuickTestCasesPage({ active, onReplayCase, onNewQuickTest }: QuickTestCasesPageProps) {
  const [platformFilter, setPlatformFilter] = useState<'' | QuickTestPlatformId>('');
  const [data, setData] = useState<QuickTestCasesResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<ApiErrorBody | null>(null);
  const [selectedPath, setSelectedPath] = useState<string | null>(null);
  const [replayingPath, setReplayingPath] = useState<string | null>(null);
  const [sandboxOverride, setSandboxOverride] = useState(false);
  const [appOverride, setAppOverride] = useState('');

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const response = await controlPlaneClient.quickTestCases(platformFilter || undefined, signal);
      if (signal?.aborted) return;
      setData(response);
      setSelectedPath(current => {
        if (current && response.cases.some(item => item.path === current)) return current;
        return response.cases[0]?.path ?? null;
      });
    } catch (caught) {
      if (signal?.aborted) return;
      const apiError = toApiError(caught);
      if (apiError.code !== 'aborted') setError(apiError);
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [platformFilter]);

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [active, load]);

  const selectedCase: QuickTestProjectCase | null = data?.cases.find(item => item.path === selectedPath) ?? null;

  const triggerReplay = async (item: QuickTestProjectCase) => {
    if (!item.selectable || replayingPath) return;
    setReplayingPath(item.path);
    try {
      const payload: QuickTestReplayPayload = {
        casePath: item.path,
        ...(appOverride.trim() ? { app: appOverride.trim() } : {}),
        ...(item.platform === 'windows' && sandboxOverride ? { sandbox: 'wsb' } : {}),
      };
      await onReplayCase(payload);
    } finally {
      setReplayingPath(null);
    }
  };

  return (
    <div className="quick-test-cases-page">
      <div className="toolbar">
        <div className="toolbar-controls">
          <div className="control-group">
            <label htmlFor="quick-test-cases-platform">Platform</label>
            <select
              id="quick-test-cases-platform"
              value={platformFilter}
              onChange={event => setPlatformFilter(event.target.value as '' | QuickTestPlatformId)}
            >
              {PLATFORM_FILTERS.map(item => (
                <option key={item.id || 'all'} value={item.id}>{item.label}</option>
              ))}
            </select>
          </div>
          <span className="status-pill">{data ? `${data.cases.length} case${data.cases.length === 1 ? '' : 's'}` : loading ? 'Scanning…' : 'Ready'}</span>
        </div>
        <div className="toolbar-actions">
          <button className="button button--compact" type="button" onClick={() => void load()} disabled={loading}>
            <RefreshCw size={14} aria-hidden="true" />
            <span>Refresh</span>
          </button>
          <button className="button button--primary button--compact" type="button" onClick={onNewQuickTest}>
            New Quick Test
          </button>
        </div>
      </div>

      {error && (
        <div className="error-box" role="alert">
          <strong>{error.message}</strong>
          {error.action && <p>{error.action}</p>}
        </div>
      )}

      {data?.truncated && (
        <div className="status-banner" role="status">
          Showing the first {data.cases.length} Case files under <code>{data.root}</code>.
        </div>
      )}

      {!loading && data && data.cases.length === 0 ? (
        <section className="operation-card quick-test-cases-empty">
          <header className="card-header">
            <h2>No saved Cases yet</h2>
          </header>
          <div className="quick-test-fields">
            <p>Run a passing Quick Test and choose <strong>Save Case</strong> to store reusable <code>.fsq.yaml</code> files under <code>fsq-tests/</code> without initializing a Workspace.</p>
            <div>
              <button className="button button--primary" type="button" onClick={onNewQuickTest}>
                Start a Quick Test
              </button>
            </div>
          </div>
        </section>
      ) : (
        <div className="quick-test-cases-grid">
          <section className="operation-card quick-test-cases-list-card" aria-label="Saved project Cases">
            <header className="card-header">
              <div>
                <h2>Project Cases</h2>
                <p>Read-only scan of <code>fsq-tests/**/*.fsq.yaml</code></p>
              </div>
            </header>
            <div className="quick-test-cases-groups">
              {loading && !data ? (
                <p className="quick-test-muted">Scanning <code>fsq-tests/</code>…</p>
              ) : (
                (data?.groups ?? []).map(group => (
                  <div key={`${group.platform}/${group.module}`} className="quick-test-case-group">
                    <div className="quick-test-case-group-header">
                      <span className="quick-test-badge">{group.platform}</span>
                      <strong>{group.module}</strong>
                      <span className="quick-test-muted">{group.cases.length}</span>
                    </div>
                    <ul className="quick-test-case-items">
                      {group.cases.map(item => {
                        const selected = item.path === selectedPath;
                        return (
                          <li key={item.path}>
                            <button
                              type="button"
                              className={`quick-test-case-item${selected ? ' quick-test-case-item--selected' : ''}`}
                              aria-current={selected ? 'true' : undefined}
                              onClick={() => { setSelectedPath(item.path); setAppOverride(''); setSandboxOverride(false); }}
                            >
                              <span className="quick-test-case-item-title">
                                <FileCode2 size={14} aria-hidden="true" />
                                <span>{item.name}</span>
                              </span>
                              <span className="quick-test-case-item-meta">
                                <span>{item.slug}.fsq.yaml</span>
                                <span>{item.validationStatus === 'validated' ? `${item.commandCount} steps` : 'Invalid'}</span>
                              </span>
                            </button>
                          </li>
                        );
                      })}
                    </ul>
                  </div>
                ))
              )}
            </div>
          </section>

          <section className="operation-card quick-test-case-detail-card" aria-label="Case detail and replay">
            {selectedCase ? (
              <>
                <header className="card-header quick-test-case-detail-header">
                  <div>
                    <h2>{selectedCase.name}</h2>
                    <p><code>{selectedCase.path}</code></p>
                  </div>
                  <button
                    className="button button--primary button--compact"
                    type="button"
                    disabled={!selectedCase.selectable || Boolean(replayingPath)}
                    onClick={() => void triggerReplay(selectedCase)}
                  >
                    <Play size={14} aria-hidden="true" />
                    <span>{replayingPath === selectedCase.path ? 'Starting…' : 'Replay Case'}</span>
                  </button>
                </header>
                <div className="quick-test-case-detail-body">
                  <dl className="quick-test-case-meta">
                    <div><dt>Platform</dt><dd>{selectedCase.platform ?? 'Unknown'}</dd></div>
                    <div><dt>Module</dt><dd>{selectedCase.module}</dd></div>
                    <div><dt>Steps</dt><dd>{selectedCase.commandCount}</dd></div>
                    <div><dt>Target appId</dt><dd><code>{selectedCase.appId ?? '—'}</code></dd></div>
                    <div><dt>Status</dt><dd>{selectedCase.validationStatus}</dd></div>
                  </dl>

                  {selectedCase.diagnostics.length > 0 && (
                    <div className="error-box" role="alert">
                      <strong>Validation issues</strong>
                      <ul>
                        {selectedCase.diagnostics.map((diag, idx) => <li key={idx}>{diag}</li>)}
                      </ul>
                    </div>
                  )}

                  {selectedCase.selectable && (
                    <div className="quick-test-replay-overrides">
                      <div className="quick-test-modal-field">
                        <label htmlFor="quick-test-replay-app-override">Optional app / executable override</label>
                        <input
                          id="quick-test-replay-app-override"
                          type="text"
                          value={appOverride}
                          placeholder={selectedCase.appId ? `Default: ${selectedCase.appId}` : 'Preset ID, appId, or .exe path'}
                          onChange={event => setAppOverride(event.target.value)}
                        />
                      </div>
                      {selectedCase.platform === 'windows' && (
                        <label className="quick-test-checkbox" htmlFor="quick-test-replay-wsb">
                          <input
                            id="quick-test-replay-wsb"
                            type="checkbox"
                            checked={sandboxOverride}
                            onChange={event => setSandboxOverride(event.target.checked)}
                          />
                          <span>Run strict replay inside Windows Sandbox (wsb)</span>
                        </label>
                      )}
                    </div>
                  )}

                  <div className="quick-test-case-yaml-section">
                    <h3>Case YAML</h3>
                    {selectedCase.yamlPreview ? (
                      <pre className="quick-test-yaml-preview" aria-label="Saved Case YAML"><code>{selectedCase.yamlPreview}</code></pre>
                    ) : (
                      <p className="quick-test-muted">YAML preview unavailable.</p>
                    )}
                  </div>
                </div>
              </>
            ) : (
              <div className="quick-test-fields">
                <p className="quick-test-muted">Select a Case to inspect its YAML and trigger strict replay.</p>
              </div>
            )}
          </section>
        </div>
      )}
    </div>
  );
}
