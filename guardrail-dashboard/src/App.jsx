import { useEffect, useState } from 'react';
import Dashboard from './Dashboard';
import GovernancePanel from './GovernancePanel';
import { ConnectSdk, Help } from './OperatorGuide';
import { graphSnapshot, monitoringState, useDashboardApi } from './dashboardData';
import { Shield, Activity, Terminal, CircleHelp } from 'lucide-react';

const TABS = [
  { id: 'vitals', label: 'Overview', icon: <Activity size={14} /> },
  { id: 'governance', label: 'Governance', icon: <Shield size={14} /> },
  { id: 'connect', label: 'Connect SDK', icon: <Terminal size={14} /> },
  { id: 'help', label: 'Help', icon: <CircleHelp size={14} /> },
];
const SELECTED_MODEL_KEY = 'guardrails:selected-model-id';

function selectedModelResponse(result, modelId) {
  return result.data?.model_id && result.data.model_id !== modelId
    ? { data: null, error: 'Model ID mismatch' }
    : result;
}

function App() {
  const [activeTab, setActiveTab] = useState('vitals');
  const [preferredModel, setPreferredModel] = useState(() => {
    try {
      return window.localStorage.getItem(SELECTED_MODEL_KEY);
    } catch {
      return null;
    }
  });
  const modelList = useDashboardApi('/api/models', 10000);
  const models = Array.isArray(modelList.data) ? modelList.data : [];
  const selectedModel = models.find(model => model.model_id === preferredModel) ?? models[0];
  const selectedModelId = selectedModel?.model_id;
  if (selectedModelId && selectedModelId !== preferredModel) setPreferredModel(selectedModelId);
  const modelPath = selectedModelId && encodeURIComponent(selectedModelId);
  const showMonitoring = modelPath && ['vitals', 'connect'].includes(activeTab);
  const registration = selectedModelResponse(useDashboardApi(showMonitoring ? `/api/models/${modelPath}/status` : null), selectedModelId);
  const latest = selectedModelResponse(useDashboardApi(showMonitoring ? `/api/vitals/latest?model_id=${modelPath}` : null), selectedModelId);
  const governance = selectedModelResponse(useDashboardApi(modelPath && activeTab !== 'help' ? `/api/governance/latest?model_id=${modelPath}` : null), selectedModelId);
  const graph = graphSnapshot(latest.data, governance.data);
  const monitoring = monitoringState(registration, latest, governance, graph.trace);
  const modelsError = modelList.error ?? (modelList.data !== null && !Array.isArray(modelList.data) ? 'Invalid models response' : null);

  useEffect(() => {
    if (!selectedModelId) return;
    try {
      window.localStorage.setItem(SELECTED_MODEL_KEY, selectedModelId);
    } catch {
      // Selection still works when browser storage is unavailable.
    }
  }, [selectedModelId]);

  return (
    <div className="min-h-screen">
      <header className="console-header">
        <span className="console-brand"><Shield size={16} aria-hidden="true" />Guardrail AI</span>
        <nav className="console-nav" aria-label="Dashboard sections">
          {TABS.map(tab => (
            <button
              type="button"
              key={tab.id}
              onClick={() => setActiveTab(tab.id)}
              aria-pressed={activeTab === tab.id}
            >
              {tab.icon}
              {tab.label}
            </button>
          ))}
        </nav>
        {selectedModelId && (
          <div className="console-select">
            <label htmlFor="model-selector">Model</label>
            <select
              id="model-selector"
              value={selectedModelId}
              onChange={event => setPreferredModel(event.target.value)}
            >
              {models.map(model => (
                <option key={model.model_id} value={model.model_id}>
                  {model.model_name === model.model_id
                    ? model.model_id
                    : `${model.model_name} (${model.model_id})`}
                </option>
              ))}
            </select>
          </div>
        )}
      </header>

      {/* Tab Content */}
      {activeTab !== 'help' && modelList.loading && <p role="status" className="console-page text-console-muted">Loading models...</p>}
      {activeTab !== 'help' && modelsError && <p role="alert" className="console-page text-console-critical">Failed to load models ({modelsError})</p>}
      {!modelList.loading && !modelsError && !selectedModelId && ['vitals', 'governance'].includes(activeTab) && (
        <p className="console-page text-console-muted">No models registered yet</p>
      )}
      {selectedModelId && activeTab === 'vitals' && (
        <Dashboard key={selectedModelId} model={selectedModel} registration={registration.data} latest={latest}
          governance={governance} graph={graph} monitoring={monitoring} />
      )}
      {selectedModelId && activeTab === 'governance' && (
        <GovernancePanel key={selectedModelId} modelId={selectedModelId} latest={governance} />
      )}
      {activeTab === 'connect' && <ConnectSdk model={selectedModel} registration={registration.data} monitoring={monitoring} />}
      {activeTab === 'help' && <Help />}
    </div>
  );
}

export default App;
