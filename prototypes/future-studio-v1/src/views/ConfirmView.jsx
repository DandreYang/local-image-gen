import { useRef, useState } from "react";
import { Check, X } from "@phosphor-icons/react";
import { Header } from "../components/Header.jsx";
import { StageLabel } from "../components/StageLabel.jsx";
import { PageAlert } from "../components/PageAlert.jsx";
import { useDialogFocus } from "../hooks/useDialogFocus.js";
import { apiThumbUrl } from "../studio-api.js";
import { libraryItemTitle, providerLabel } from "../studio-options.js";

const ASPECT_SOURCE_NOTE = { prompt: "按描述推断", default: "默认", template: "按模板", provider: "按该通路能出的画幅" };

export function ConfirmView({
  brief,
  prompt,
  referenceUrls,
  onDraft,
  onRemoveReference,
  onBack,
  onConfirm,
  onOptimize,
  optimizing,
  optimizeNote,
  intent,
  requestedProvider,
  baseImage,
  onLibrary,
  ready,
  backendState,
  fixture,
  canUseBackend,
  loading,
  error,
}) {
  const ref = useRef(null);
  useDialogFocus(onBack, ref);
  const jobs = brief?.jobs || [];
  const [activeId, setActiveId] = useState(jobs[0]?.id);
  const first = jobs.find((job) => job.id === activeId) || jobs[0] || {};
  const requirements = Array.isArray(brief?.requirements) ? brief.requirements : [];
  const aspectNote = ASPECT_SOURCE_NOTE[brief?.aspect_source] || "";
  return (
    <main className="studio-view focus-view" data-view="confirm">
      <div className="modal-background" inert aria-hidden="true">
        <Header onHome={onBack} onLibrary={onLibrary} ready={ready} backendState={backendState} fixture={fixture} compact />
        <div className="focus-underlay"><StageLabel>CREATE 01</StageLabel><h1>描述你想看到的画面</h1></div>
      </div>
      <section ref={ref} className="confirm-panel confirm-panel-live" role="dialog" aria-modal="true" aria-labelledby="confirm-title">
        <div className="panel-heading">
          <div><StageLabel>生成确认</StageLabel><h2 id="confirm-title">将生成 {jobs.length} 张{brief?.mode === "candidates" ? "候选" : "图片"}</h2></div>
          <button className="icon-button" type="button" onClick={onBack} aria-label="关闭确认" disabled={loading}><X size={22} weight="light" aria-hidden="true" /></button>
        </div>
        {intent === "revision" && baseImage ? (
          <div className="confirm-base">
            <img src={apiThumbUrl(baseImage.url || baseImage.id)} alt="" />
            <div><span>{(first.images || []).includes(baseImage.id) ? "以这张作品为底" : "原作品（当前未作为参考）"}</span><strong>{prompt || libraryItemTitle(baseImage)}</strong></div>
          </div>
        ) : (
          <p className="confirm-prompt">{prompt}</p>
        )}
        {intent === "revision" && requirements.length > 0 && (
          <div className="confirm-requirements">
            <span>本次修改要求</span>
            <ol>{requirements.map((item) => <li key={item}>{item}</li>)}</ol>
          </div>
        )}
        {(first.images || []).length > 0 && <div className="confirm-reference-list" aria-label="当前稿参考图">{first.images.map((id, index) => <div className="confirm-reference-item" key={`${id}:${index}`}><img src={apiThumbUrl(id)} alt={`当前稿参考图 ${index + 1}`} /><span>{index + 1} · {{auto:'自动',identity:'人物身份',style:'视觉风格',layout:'构图版式',product:'产品'}[first.reference_roles?.[index] || 'auto']}</span><button type="button" className="text-button" onClick={() => onRemoveReference(first.id, index)} disabled={loading || optimizing}>移除参考图 {index + 1}</button></div>)}</div>}

        <dl className="fact-grid">
          <div><dt>通路 / 模型</dt><dd>{providerLabel(requestedProvider, first.provider)} · {first.model_display_name || first.model || "默认"}</dd></div>
          <div><dt>模板</dt><dd>{brief?.template_label || brief?.template || "自动"}</dd></div>
          <div><dt>比例 / 清晰度</dt><dd>{first.aspect || "按模板"} · {first.resolution || "默认"}{aspectNote && intent !== "revision" ? <small>比例{aspectNote}，可在首屏设置里改</small> : null}</dd></div>
          <div><dt>质量 / 数量</dt><dd>{first.quality || "auto"} · {jobs.length} 张</dd></div>
        </dl>
        {jobs.length > 1 && <div className="draft-tabs" role="group" aria-label="逐稿确认">{jobs.map((job, index) => <button type="button" key={job.id} aria-pressed={first.id === job.id} onClick={() => setActiveId(job.id)} disabled={loading || optimizing}>第 {index + 1} 稿{job.style ? ` · ${job.style}` : ""}</button>)}</div>}
        <label className="draft-editor">
          <span>第 {jobs.indexOf(first) + 1} 稿 · 真正发送给模型的画面说明</span>
          <textarea aria-label="真正发送给模型的画面说明" value={first.draft || first.prompt || ""} onChange={(event) => onDraft(first.id, event.target.value)} rows={5} disabled={loading || optimizing} />
        </label>
        <div className="draft-tools">
          <button type="button" className="text-button" onClick={() => onOptimize(first.id)} disabled={loading || optimizing || !canUseBackend}>
            {optimizing ? "正在改写…" : "用 AI 改写终稿"}
          </button>
          <span className="draft-tools-note">只改写当前稿，消耗文本额度；不点就不会调用。</span>
          {brief?.mode === "candidates" && jobs.length > 1 && <button type="button" className="text-button" onClick={() => onDraft(first.id, first.draft || first.prompt || "", true)} disabled={loading || optimizing}>将当前稿同步到所有候选</button>}
          {optimizeNote && <span className="draft-tools-result" role="status">{optimizeNote}</span>}
        </div>
        {(brief?.warnings || []).length > 0 && <ul className="confirm-warnings">{brief.warnings.map((warning) => <li key={warning}>{warning}</li>)}</ul>}
        <PageAlert message={error} />
        <div className="consent-note"><Check size={18} aria-hidden="true" />取消不会消耗图像配额，确认后才开始生成。</div>
        <div className="panel-actions">
          <button className="secondary-action" type="button" onClick={onBack} disabled={loading}>返回修改</button>
          <button className="primary-action" type="button" onClick={onConfirm} disabled={loading || optimizing || !canUseBackend}>{loading ? "正在启动…" : "确认并生成"}</button>
        </div>
      </section>
    </main>
  );
}
