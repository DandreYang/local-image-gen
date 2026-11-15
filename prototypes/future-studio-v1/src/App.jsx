import { useEffect, useMemo, useRef, useState } from "react";
import { createBrief, loadLibrary, lookAtImage, optimizeDraft, reviseImage, uploadReferences } from "./studio-api.js";
import {
  DEFAULT_SETTINGS, auxiliaryCallLabel, aspectOptionsFor, connectRows, getRuntimeAccess, normalizeSettingsForModel,
  providerForSelection, providerUsable, qualityOptionsFor, resolutionOptionsFor,
  revisionAspect, settingsFromItem, usableModelOptions,
} from "./studio-options.js";
import {
  completionDeliveryPlan, completionVersionChain, isCurrentBatchSnapshot, buildRevisionJob, buildVersionChain, isBatchRunning,
  mergeReferenceFiles, resolveRecoveryView, updateJobDraft, matchBatchOutputs,
  validateBriefCapabilities, removeJobReference,
} from "./studio-state.js";
import { getViewFromUrl, readRecovery, writeRecovery } from "./studio-helpers.js";
import { useSubmission } from "./hooks/useSubmission.js";
import { useBatchPolling } from "./hooks/useBatchPolling.js";
import { useCapabilities } from "./hooks/useCapabilities.js";
import { useLibraryActions } from "./hooks/useLibraryActions.js";
import { StartView } from "./views/StartView.jsx";
import { ConfirmView } from "./views/ConfirmView.jsx";
import { GeneratingView } from "./views/GeneratingView.jsx";
import { CandidatesView } from "./views/CandidatesView.jsx";
import { RefineView } from "./views/RefineView.jsx";
import { CompareView } from "./views/CompareView.jsx";
import { ExportView } from "./views/ExportView.jsx";
import { LibraryView } from "./views/LibraryView.jsx";
import { ErrorView } from "./views/ErrorView.jsx";

export function App() {
  const requestedView = getViewFromUrl();
  const [recovered] = useState(readRecovery);
  const initialView = resolveRecoveryView(requestedView, recovered);
  const [view, setViewState] = useState(initialView);
  const viewRef = useRef(initialView);
  const [prompt, setPrompt] = useState(recovered.prompt || "");
  const [references, setReferences] = useState((recovered.referenceIds || []).map((id) => ({id, name: id.split("/").pop()})));
  const [referenceUrls, setReferenceUrls] = useState([]);
  const [referenceIds, setReferenceIds] = useState(recovered.referenceIds || []);
  const [referenceRoles, setReferenceRoles] = useState(recovered.referenceRoles || []);
  const [settings, setSettings] = useState({ ...DEFAULT_SETTINGS, ...(recovered.settings || {}) });
  const [libraryItems, setLibraryItems] = useState([]);
  const [brief, setBrief] = useState(recovered.brief || null);
  const [batch, setBatch] = useState(recovered.batch || null);
  const [batchStartedAt, setBatchStartedAt] = useState(recovered.batchStartedAt || null);
  const [generatedItems, setGeneratedItems] = useState(recovered.generatedItems || []);
  const [selectedItem, setSelectedItem] = useState(recovered.selectedItem || null);
  const [versions, setVersions] = useState(recovered.versions || []);
  const [critique, setCritique] = useState(recovered.critique || null);
  const [instruction, setInstruction] = useState(recovered.instruction || "");
  const [intent, setIntent] = useState(recovered.intent || "initial");
  const [pendingCompletion, setPendingCompletion] = useState(null);
  const [deliveredBatchIds, setDeliveredBatchIds] = useState(recovered.deliveredBatchIds || []);
  const deliveredRef = useRef(new Set(recovered.deliveredBatchIds || []));
  const [loading, setLoading] = useState(false);
  const [optimizing, setOptimizing] = useState(false);
  const [optimizeNote, setOptimizeNote] = useState("");
  const [error, setError] = useState(recovered.error || "");
  const [retryIntent, setRetryIntent] = useState(recovered.retryIntent || null);
  const operationRef = useRef(0);
  const deliveryContextRef = useRef(), completionLibrariesRef = useRef(new Map());
  const ops = {
    begin: () => { operationRef.current += 1; return operationRef.current; },
    isCurrent: (id, expectedView) => operationRef.current === id && (!expectedView || viewRef.current === expectedView),
  };
  const { capabilities, checking, reload: recheckCapabilities } = useCapabilities({ setSettings, onError: setError });

  useEffect(() => {
    if (requestedView === initialView) return;
    const url = new URL(window.location.href);
    url.searchParams.set("state", initialView);
    window.history.replaceState({}, "", url);
  }, []);
  const usableProviders = useMemo(() => capabilities.providers.filter(providerUsable), [capabilities.providers]);
  const declaredFixture = import.meta.env.PROD ? "dynamic" : import.meta.env.VITE_STUDIO_FIXTURE === true;
  const runtimeFixture = capabilities.doctor?.studio_runtime?.fixture;
  const fixture = runtimeFixture === true;
  const runtimeAccess = getRuntimeAccess({
    doctorSuccess: capabilities.doctor?.success,
    declaredFixture,
    runtimeFixture,
    usableProviderCount: usableProviders.length,
  });
  const ready = runtimeAccess.canUse;
  const backendState = runtimeAccess.backendState;
  const runtimeModeError = runtimeAccess.modeError;
  const canUseStudioBackend = runtimeAccess.canUse;
  const modelOptions = useMemo(
    () => usableModelOptions(capabilities.models, capabilities.providers, settings.provider),
    [capabilities.models, capabilities.providers, settings.provider],
  );
  const effectiveProvider = providerForSelection(settings.provider, settings.model, modelOptions, usableProviders);
  const effectiveModel = settings.model || capabilities.providers.find((row) => row.provider === effectiveProvider)?.default_model || "";
  const modelInfo = capabilities.models.find((row) => row.provider === effectiveProvider && row.model === effectiveModel);
  const aspectOptions = useMemo(
    () => aspectOptionsFor(capabilities.models, effectiveProvider || settings.provider, settings.model || effectiveModel),
    [capabilities.models, settings.provider, effectiveProvider, settings.model, effectiveModel],
  );
  const connectRowsList = useMemo(() => connectRows(capabilities.providers), [capabilities.providers]);
  const batchRunning = isBatchRunning(batch);
  const canGenerate = canUseStudioBackend && !batchRunning && Boolean(fixture || settings.provider === "auto" || usableProviders.some((row) => row.provider === settings.provider));
  const qualityOptions = qualityOptionsFor(modelInfo);
  const resolutionOptions = resolutionOptionsFor(modelInfo);
  const workPrompt = selectedItem ? String(selectedItem.prompt_original || selectedItem.prompt_used || "") : prompt;
  function markBatchDelivered(id) {
    if (!id || deliveredRef.current.has(id)) return;
    const ids = [...deliveredRef.current, id].slice(-64);
    deliveredRef.current = new Set(ids); setDeliveredBatchIds(ids);
  }
  function setView(next, replace = false) {
    operationRef.current += 1;
    setLoading(false);
    // Errors belong to their step; refine/error set their own message first.
    if (!["refine", "error"].includes(next)) setError("");
    viewRef.current = next;
    setViewState(next);
    const url = new URL(window.location.href);
    url.searchParams.set("state", next);
    window.history[replace ? "replaceState" : "pushState"]({}, "", url);
  }

  async function refreshLibrary() {
    const payload = await loadLibrary();
    setLibraryItems(payload.items || []);
    return payload.items || [];
  }

  const { importFiles, toggleFavorite, removeLibraryItem } = useLibraryActions({
    ops,
    setLoading,
    setError,
    setLibraryItems,
    refreshLibrary,
    onTrashed: (item) => { if (selectedItem?.id === item.id) { setSelectedItem(null); setVersions([]); } },
  });

  useEffect(() => {
    let active = true;
    loadLibrary()
      .then((library) => active && setLibraryItems(library.items || []))
      .catch((cause) => active && setError(`素材库读取失败：${cause.message}`));
    const onPop = () => { operationRef.current += 1; setLoading(false); const next = getViewFromUrl(); viewRef.current = next; setViewState(next); };
    window.addEventListener("popstate", onPop);
    return () => { active = false; window.removeEventListener("popstate", onPop); };
  }, []);

  useEffect(() => {
    const urls = references.map((file) => file.id ? `/studio-api/media/${file.id}` : URL.createObjectURL(file));
    setReferenceUrls(urls);
    return () => urls.filter((url) => url.startsWith("blob:")).forEach((url) => URL.revokeObjectURL(url));
  }, [references]);

  useEffect(() => {
    setSettings((current) => normalizeSettingsForModel(current, modelInfo));
  }, [modelInfo, settings.provider, settings.quality, settings.resolution]);

  useEffect(() => {
    const current = aspectOptions.find((row) => row.value === settings.aspect);
    if (current?.disabled) setSettings((state) => ({ ...state, aspect: "" }));
  }, [aspectOptions, settings.aspect]);

  const submission = useSubmission({ recovered, assertRuntimeSafe,
    onStart: () => { completionLibrariesRef.current.clear(); deliveryContextRef.current.currentBatchId = null; setError(""); setView("generating"); },
    onSnapshot: (snapshot) => { deliveryContextRef.current.currentBatchId = snapshot.batch_id; setBatch(snapshot); setBatchStartedAt((value) => value || Date.now()); },
    onError: (cause) => { setError(cause.message); setRetryIntent(intent); setView("error"); },
  });
  deliveryContextRef.current = { currentBatchId:submission.pendingRequest ? null : batch?.batch_id, selectedItem, versions, generatedItems, libraryItems };
  useEffect(() => {
    writeRecovery({ prompt, settings, brief, batch, batchStartedAt, generatedItems, selectedItem, versions, critique, instruction, intent, view, retryIntent, error, referenceIds, referenceRoles, deliveredBatchIds, pendingRequest: submission.pendingRequest });
  }, [prompt, settings, brief, batch, batchStartedAt, generatedItems, selectedItem, versions, critique, instruction, intent, view, retryIntent, error, referenceIds, referenceRoles, deliveredBatchIds, submission.pendingRequest]);

  useBatchPolling({
    batch: submission.pendingRequest ? null : batch,
    intent,
    pollEpoch: submission.pollEpoch,
    onDisconnect: submission.onDisconnect,
    onSnapshot: (snapshot) => { if (isCurrentBatchSnapshot(snapshot, deliveryContextRef.current.currentBatchId)) setBatch(snapshot); },
    resolveOutputs: async (snapshot) => {
      const items = await refreshLibrary();
      if (isCurrentBatchSnapshot(snapshot, deliveryContextRef.current.currentBatchId)) completionLibrariesRef.current.set(snapshot.batch_id, items);
      return matchBatchOutputs(items, snapshot);
    },
    onDone: (_snapshot, outputs) => {
      const current = deliveryContextRef.current;
      const libraryItems = completionLibrariesRef.current.get(_snapshot.batch_id) || current.libraryItems; completionLibrariesRef.current.delete(_snapshot.batch_id);
      const plan = completionDeliveryPlan(_snapshot, { ...current, view:viewRef.current, deliveredBatchIds:[...deliveredRef.current] });
      if (plan === 'stale') return;
      const jobWarning = (_snapshot.jobs || []).filter((row) => row.status !== "done" || row.warning).map((row) => row.error || row.warning).filter(Boolean).join("；");
      if (plan === 'pending') { setPendingCompletion({ intent, items:outputs, batch_id:_snapshot.batch_id, warning:jobWarning }); return; }
      markBatchDelivered(_snapshot.batch_id);
      if (plan === 'replay') {
        if (intent !== 'revision') setGeneratedItems(outputs);
        if (viewRef.current === 'generating') setView(current.selectedItem ? 'refine' : 'candidates', true);
        return;
      }
      if (intent === "revision" && outputs[0]) {
        setSelectedItem(outputs[0]);
        setVersions(completionVersionChain({ ...current, libraryItems, outputs }, outputs[0]));
        setInstruction(""); setView("refine", true);
      } else { setGeneratedItems(outputs); setView("candidates", true); }
      if (jobWarning) setError(jobWarning);
    },
    onFail: (cause, snapshot) => {
      completionLibrariesRef.current.delete(snapshot?.batch_id);
      if (!isCurrentBatchSnapshot(snapshot, deliveryContextRef.current.currentBatchId)) return;
      const message = cause.message || String(cause);
      setError(message);
      setRetryIntent(intent);
      if (snapshot) setBatch(snapshot);
      setView("error", true);
    },
  });

  function changeProvider(provider) {
    const row = capabilities.providers.find((item) => item.provider === provider);
    setSettings((current) => ({ ...current, provider, model: row?.default_model || "" }));
  }

  function syncSettingsFromItem(item) {
    if (!item) return "";
    const { warning, apply } = settingsFromItem(item, { fixture, usableProviders, models: capabilities.models, fallbackProvider: settings.provider });
    setSettings(apply);
    return warning;
  }

  function assertRuntimeSafe() {
    if (canUseStudioBackend) return true;
    setError(runtimeModeError || (backendState === "no-provider" ? "还没有可用的生图通路，先在下方接通一条。" : "本机 Studio 当前没有可用的图像通路。"));
    return false;
  }

  function addReferenceFiles(files) {
    if (loading) return;
    operationRef.current += 1;
    const result = mergeReferenceFiles(references, Array.from(files || []), Math.min(4, modelInfo?.max_reference_images ?? 4));
    if (result.error) { setError(result.error); return; }
    setReferences(result.items);
    setReferenceIds([]);
    setReferenceRoles(result.items.map((_file, index) => referenceRoles[index] || "auto"));
    setError("");
  }

  function removeReference(index) {
    if (loading) return;
    operationRef.current += 1;
    setReferences((items) => items.filter((_item, row) => row !== index));
    setReferenceIds((items) => items.filter((_item, row) => row !== index));
    setReferenceRoles((items) => items.filter((_item, row) => row !== index));
    setError("");
  }

  async function prepareInitial() {
    if (!assertRuntimeSafe()) return;
    if (batchRunning || submission.pendingRequest) { setError("已有生成任务正在运行，请等待完成后再开始下一批。"); return; }
    if (!prompt.trim()) { setError("先描述你想看到的画面。"); return; }
    const operationId = ops.begin();
    setLoading(true); setError(""); setPendingCompletion(null); setOptimizeNote("");
    try {
      let images = referenceIds;
      if (references.length && !images.length) {
        const uploaded = await uploadReferences(references.filter((file) => !file.id));
        images = references.map((file) => file.id || uploaded.shift());
        if (!ops.isCurrent(operationId, "start")) return;
        setReferenceIds(images);
        setReferences((rows) => rows.map((file, index) => ({ id: images[index], name: file.name, size: file.size, lastModified: file.lastModified, type: file.type })));
      }
      const card = await createBrief({ prompt: prompt.trim(), ...settings, provider: settings.model ? effectiveProvider : settings.provider, images, reference_roles: images.map((_id, index) => referenceRoles[index] || "auto"), candidate_count: settings.candidate_count ? Number(settings.candidate_count) : undefined });
      if (!ops.isCurrent(operationId, "start")) return;
      setBrief(card); setIntent("initial"); setView("confirm");
    } catch (cause) { if (operationRef.current === operationId) setError(cause.message || String(cause)); }
    finally { if (operationRef.current === operationId) setLoading(false); }
  }

  function updateDraft(jobId, value, sync = false) {
    setBrief((current) => updateJobDraft(current, jobId, value, sync));
  }

  async function optimizeCurrentDraft(jobId) {
    const job = brief?.jobs?.find((row) => row.id === jobId);
    if (!job) return;
    if (!assertRuntimeSafe()) return;
    const optimizingBrief = brief, optimizingOperation = operationRef.current;
    setOptimizing(true); setOptimizeNote("");
    try {
      const payload = await optimizeDraft({ prompt: job.draft || job.prompt, provider: job.provider, model: job.model, aspect: job.aspect, profile: job.profile });
      setBrief((current) => {
        const latest = current?.jobs?.find((row) => row.id === jobId);
        return current === optimizingBrief && latest && latest.draft === job.draft ? updateJobDraft(current, jobId, payload.draft) : current;
      });
      if (operationRef.current !== optimizingOperation) return;
      const who = payload.backend?.provider ? `${payload.backend.provider}${payload.backend.model ? ` · ${payload.backend.model}` : ""}` : "本地";
      setOptimizeNote(`已由 ${who} 处理（${auxiliaryCallLabel(payload)}），可继续手改。`);
    } catch (cause) {
      if (operationRef.current !== optimizingOperation) return;
      setOptimizeNote(`改写失败：${cause.message || String(cause)}，已保留原稿。`);
    } finally {
      setOptimizing(false);
    }
  }

  async function startCurrentBrief(nextIntent = intent) {
    if (!brief?.jobs?.length) {
      setError("没有可重试的任务，请返回修改。");
      return;
    }
    if (!assertRuntimeSafe()) return;
    if (batchRunning || submission.pendingRequest) { setError("已有生成任务正在运行，请等待完成后再开始下一批。"); return; }
    const capabilityError = fixture ? "" : validateBriefCapabilities(brief, capabilities.models);
    if (capabilityError) { setError(capabilityError); return; }
    setIntent(nextIntent); setBatch(null); setBatchStartedAt(Date.now()); setPendingCompletion(null);
    await submission.submit({ jobs: brief.jobs, mode: brief.mode, template: brief.template,
      candidate_count: brief.candidate_count, parent: nextIntent === "revision" ? selectedItem?.id : undefined,
      session_id: selectedItem?.session_id });
  }

  async function retryIncomplete(allowUncertain = false) {
    if (!batch || batchRunning) return;
    await submission.retry(batch, allowUncertain);
  }

  function selectCandidate(item) {
    const warning = syncSettingsFromItem(item);
    setSelectedItem(item); setVersions([item]); setCritique(null); setInstruction(""); setError(warning); setPendingCompletion(null); setView("refine");
  }

  async function getCritique() {
    if (!selectedItem) return;
    if (!assertRuntimeSafe()) return;
    const operationId = ops.begin();
    setLoading(true); setError("");
    try {
      const result = await lookAtImage({ image: selectedItem.id, draft: selectedItem.prompt_used || selectedItem.prompt_original || "", brief: workPrompt });
      if (!ops.isCurrent(operationId, "refine")) return;
      setCritique(result);
    } catch (cause) { if (operationRef.current === operationId) setError(cause.message || String(cause)); }
    finally { if (operationRef.current === operationId) setLoading(false); }
  }

  async function prepareRevision() {
    if (!selectedItem || !instruction.trim()) return;
    if (!assertRuntimeSafe()) return;
    if (batchRunning || submission.pendingRequest) { setError("已有生成任务正在运行，请等待完成后再生成下一版。"); return; }
    const operationId = ops.begin();
    setLoading(true); setError(""); setOptimizeNote("");
    try {
      const result = await reviseImage({ image: selectedItem.id, message: instruction.trim(), draft: selectedItem.prompt_used || selectedItem.prompt_original || "", brief: workPrompt, critique, images: selectedItem.reference_images || selectedItem.receipt?.reference_images || [], reference_roles: selectedItem.reference_roles || selectedItem.receipt?.reference_roles || [] });
      if (!ops.isCurrent(operationId, "refine")) return;
      const provider = settings.provider === "auto" ? selectedItem.provider || effectiveProvider || "auto" : settings.provider;
      const coerced = revisionAspect(selectedItem, settings.aspect, aspectOptions);
      const job = buildRevisionJob({ result, instruction: instruction.trim(), workPrompt, settings, selectedItem, provider, aspect: coerced.aspect });
      const warnings = ["确认前未调用外部文本或搜索模型"];
      if (coerced.note) warnings.push(coerced.note);
      setBrief({ success: true, preflight: "local", template: "edit", template_label: "继续改这张", mode: "single", jobs: [job], requirements: job.requirements, warnings });
      setIntent("revision"); setView("confirm");
    } catch (cause) { if (operationRef.current === operationId) setError(cause.message || String(cause)); }
    finally { if (operationRef.current === operationId) setLoading(false); }
  }

  function openLibraryItem(item) {
    const warning = syncSettingsFromItem(item);
    setSelectedItem(item);
    setVersions(buildVersionChain(libraryItems, item));
    setCritique(null);
    setInstruction("");
    setBrief(null);
    setRetryIntent(null);
    setError(warning);
    setPendingCompletion(null);
    setView("refine");
  }

  function switchVersion(item) {
    const warning = syncSettingsFromItem(item);
    setSelectedItem(item);
    setCritique(null);
    setInstruction("");
    setBrief(null);
    setRetryIntent(null);
    setError(warning);
    setPendingCompletion(null);
  }

  function leaveLibrary() {
    if (batchRunning || submission.pendingRequest) { setView("generating", true); return; }
    if (pendingCompletion?.items?.length) markBatchDelivered(pendingCompletion.batch_id);
    if (pendingCompletion?.intent === "revision" && pendingCompletion.items[0]) openLibraryItem(pendingCompletion.items[0]);
    else if (pendingCompletion?.items?.length) { setGeneratedItems(pendingCompletion.items); setPendingCompletion(null); setView("candidates", true); }
    else setView("start", true);
    if (pendingCompletion?.warning) setError(pendingCompletion.warning);
  }

  function resetCreation() {
    if (batchRunning || submission.pendingRequest) { setView("generating", true); return; }
    setPrompt(""); setReferences([]); setReferenceIds([]); setReferenceRoles([]); setBrief(null); setBatch(null); setBatchStartedAt(null); setGeneratedItems([]); setSelectedItem(null); setVersions([]); setCritique(null); setInstruction(""); setError(""); setRetryIntent(null); setPendingCompletion(null); setOptimizeNote(""); setView("start");
  }

  const visibleError = runtimeModeError || error;
  const shared = { ready, backendState, fixture, error: visibleError, running: batchRunning || Boolean(submission.pendingRequest), pending: Boolean(pendingCompletion), onLibrary: () => setView("library") };
  function renderView() {
  if (view === "confirm" && brief) return <ConfirmView brief={brief} prompt={intent === "revision" ? workPrompt : prompt} intent={intent} requestedProvider={settings.provider} referenceUrls={intent === "revision" ? [] : referenceUrls.length ? referenceUrls : referenceIds.map((id) => `/studio-api/media/${id}`)} baseImage={intent === "revision" ? selectedItem : null} onRemoveReference={(jobId, index) => setBrief((current) => removeJobReference(current, jobId, index))} onDraft={updateDraft} onBack={() => setView(intent === "revision" ? "refine" : "start", true)} onConfirm={() => startCurrentBrief(intent)} onOptimize={optimizeCurrentDraft} optimizing={optimizing} optimizeNote={optimizeNote} canUseBackend={canUseStudioBackend} loading={loading} {...shared} />;
  if (view === "generating") return <GeneratingView connectionError={submission.connectionError} connecting={submission.connecting} onReconnect={() => submission.reconnect(batch)} batch={batch || {jobs: brief?.jobs || []}} startedAt={batchStartedAt} provider={fixture ? "fixture" : brief?.jobs?.[0]?.provider || effectiveProvider} {...shared} />;
  if (view === "candidates") return <CandidatesView batch={batch} onRetryIncomplete={retryIncomplete} prompt={prompt} items={generatedItems} onSelect={selectCandidate} onRetry={() => setView("start", true)} onRegenerate={() => startCurrentBrief("initial")} loading={loading || batchRunning || !canUseStudioBackend} {...shared} />;
  if (view === "refine" && selectedItem) return <RefineView item={selectedItem} versions={versions} instruction={instruction} setInstruction={setInstruction} critique={critique} looking={loading} preparing={loading || batchRunning} canUseBackend={canUseStudioBackend} onLook={getCritique} onPrepareRevision={prepareRevision} onVersion={switchVersion} onCompare={() => setView("compare")} onExport={() => setView("export")} onNew={resetCreation} {...shared} />;
  if (view === "compare") return <CompareView versions={versions} onBack={() => setView("refine", true)} {...shared} />;
  if (view === "export" && selectedItem) return <ExportView onExported={(item) => setLibraryItems((items) => [item, ...items.filter((row) => row.id !== item.id)])} item={selectedItem} onBack={() => setView("refine", true)} {...shared} />;
  if (view === "library") return <LibraryView items={libraryItems} loading={loading} onImport={importFiles} onBack={leaveLibrary} onOpen={openLibraryItem} onToggleFavorite={toggleFavorite} onTrash={removeLibraryItem} {...shared} />;
  if (view === "error") return <ErrorView error={error} batch={batch} onRetryIncomplete={retryIncomplete} onRetry={() => (batch ? retryIncomplete() : brief?.jobs?.length ? startCurrentBrief(retryIntent || intent) : setView("start", true))} onBack={() => setView("start", true)} loading={loading} {...shared} />;

  return <StartView prompt={prompt} setPrompt={setPrompt} references={references.length ? references : referenceIds.map((id) => ({ name: id.split("/").pop(), id }))} referenceRoles={referenceRoles} onReferenceRole={(index, role) => setReferenceRoles((rows) => { const next = [...rows]; next[index] = role; return next; })} referenceUrls={referenceUrls.length ? referenceUrls : referenceIds.map((id) => `/studio-api/media/${id}`)} onAddReferences={addReferenceFiles} onRemoveReference={removeReference} settings={settings} effectiveProvider={effectiveProvider} providers={usableProviders} models={modelOptions} aspects={aspectOptions} qualities={qualityOptions} resolutions={resolutionOptions} onProvider={changeProvider} onSetting={(key, value) => setSettings((current) => ({ ...current, [key]: value }))} onContinue={prepareInitial} connectRows={connectRowsList} onRecheck={recheckCapabilities} checking={checking} canGenerate={canGenerate} loading={loading} {...shared} />;
  }
  return <>{view !== "generating" && (submission.pendingRequest || submission.connectionError) && <div className="global-reconnect" role="status"><span>有任务尚未确认连接结果。</span><button className="text-button" type="button" onClick={() => setView("generating")}>恢复任务连接</button></div>}{renderView()}</>;
}
