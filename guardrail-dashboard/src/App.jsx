import { useEffect, useState } from 'react';
import Dashboard from './Dashboard';
import GovernancePanel from './GovernancePanel';
import CyberBackground from './CyberBackground';
import { ConnectSdk, Help } from './OperatorGuide';
import { graphSnapshot, monitoringState, useDashboardApi } from './dashboardData';
import { Shield, Activity, Terminal, CircleHelp } from 'lucide-react';

const TABS = [
  { id: 'vitals', label: 'Vitals', icon: <Activity size={14} /> },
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
    <div className="App min-h-screen bg-[#070707] relative">
      {activeTab === 'governance' && <CyberBackground />}

      {/* Tab Bar */}
      <div className="sticky top-0 z-50 backdrop-blur-xl bg-[#070707]/80 border-b border-orange-500/15">
        <div className="flex flex-wrap items-center gap-1 px-8 py-2">
          {TABS.map(tab => (
            <button
              key={tab.id}
              onClick={() => setActiveTab(tab.id)}
              aria-pressed={activeTab === tab.id}
              className={`
                flex items-center gap-2 px-5 py-2 rounded-lg text-xs font-black uppercase tracking-wider
                transition-all duration-200
                ${activeTab === tab.id
                  ? 'bg-orange-500/15 text-orange-300 border border-orange-500/40 shadow-[0_0_12px_rgba(249,115,22,0.15)]'
                  : 'text-orange-200/40 hover:text-orange-200/70 hover:bg-orange-500/5 border border-transparent'
                }
              `}
            >
              {tab.icon}
              {tab.label}
            </button>
          ))}
          {selectedModelId && (
            <div className="ml-auto flex items-center gap-2">
              <label htmlFor="model-selector" className="text-xs font-black uppercase tracking-wider text-orange-200/60">
                Model
              </label>
              <select
                id="model-selector"
                value={selectedModelId}
                onChange={event => setPreferredModel(event.target.value)}
                className="max-w-72 rounded-lg border border-orange-500/40 bg-[#1a0b06] px-3 py-2 text-xs font-bold text-orange-200 outline-none focus:border-orange-400"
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
        </div>
      </div>

      {/* Tab Content */}
      {activeTab !== 'help' && modelList.loading && <p className="p-8 text-orange-200/60">Loading models...</p>}
      {activeTab !== 'help' && modelsError && <p role="alert" className="p-8 text-red-300">Failed to load models ({modelsError})</p>}
      {!modelList.loading && !modelsError && !selectedModelId && ['vitals', 'governance'].includes(activeTab) && (
        <p className="p-8 text-orange-200/60">No models registered yet</p>
      )}
      {selectedModelId && activeTab === 'vitals' && (
        <Dashboard key={selectedModelId} modelId={selectedModelId} latest={latest}
          governance={governance} graph={graph} monitoring={monitoring} />
      )}
      {selectedModelId && activeTab === 'governance' && (
        <div className="relative z-10">
          <div className="absolute top-[-20%] left-[20%] w-[650px] h-[500px] bg-orange-600/20 rounded-full blur-[150px] pointer-events-none z-[1]" />
          <div className="absolute top-[-18%] right-[-8%] w-[520px] h-[420px] bg-red-600/15 rounded-full blur-[130px] pointer-events-none z-[1]" />
          <GovernancePanel key={selectedModelId} modelId={selectedModelId} latest={governance} />
        </div>
      )}
      {activeTab === 'connect' && <ConnectSdk model={selectedModel} registration={registration.data} monitoring={monitoring} />}
      {activeTab === 'help' && <Help />}
    </div>
  );
}

export default App;
