export function buildVersionChain(items, selected) {
  if (!selected) return [];
  const byId = new Map((items || []).map((item) => [item.id, item]));
  const chain = [];
  const seen = new Set();
  let cursor = selected;
  while (cursor && !seen.has(cursor.id)) {
    chain.unshift(cursor);
    seen.add(cursor.id);
    cursor = cursor.parent ? byId.get(cursor.parent) : null;
  }
  return chain;
}

export function isBatchRunning(batch) {
  return Boolean(batch && ["running", "queued"].includes(batch.status));
}

export function moveOptionIndex(options, currentIndex, delta) {
  if (!options?.length) return 0;
  let next = Math.max(0, Math.min(currentIndex, options.length - 1));
  const start = next;
  do {
    next = (next + delta + options.length) % options.length;
    if (!options[next]?.disabled) return next;
  } while (next !== start);
  return currentIndex;
}

export function mergeReferenceFiles(existing, incoming, max = 4) {
  const additions = Array.from(incoming || []);
  const unsupported = additions.filter((file) => !["image/png", "image/jpeg"].includes(file.type) && !/\.(png|jpe?g)$/i.test(file.name));
  if (unsupported.length) {
    return { items: existing, error: `暂不支持 ${unsupported.map((file) => file.name).join("、")}；请选择 PNG 或 JPG。` };
  }
  const items = [...(existing || [])];
  for (const file of additions) {
    if (items.some((item) => item.name === file.name && item.size === file.size && item.lastModified === file.lastModified)) continue;
    items.push(file);
  }
  if (items.length > max) return { items: existing, error: `参考图最多 ${max} 张，请先移除一张再添加。` };
  return { items, error: "" };
}

export function parseStudioRecovery(raw) {
  if (!raw) return {};
  let value;
  try {
    value = typeof raw === "string" ? JSON.parse(raw) : raw;
  } catch (_error) {
    return {};
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  if (value.prompt != null && typeof value.prompt !== "string") return {};
  if (value.settings != null && (!value.settings || typeof value.settings !== "object" || Array.isArray(value.settings))) return {};
  if (value.intent != null && !["initial", "revision"].includes(value.intent)) return {};
  if (value.batch != null && (!value.batch || typeof value.batch !== "object" || typeof value.batch.batch_id !== "string")) return {};
  if (value.brief != null && (!value.brief || typeof value.brief !== "object" || !Array.isArray(value.brief.jobs))) return {};
  if (value.selectedItem != null && (!value.selectedItem || typeof value.selectedItem !== "object" || !value.selectedItem.id)) return {};
  if (value.retryIntent != null && !["initial", "revision"].includes(value.retryIntent)) return {};
  if (value.error != null && typeof value.error !== "string") return {};
  return {
    prompt: value.prompt || "",
    settings: value.settings || {},
    brief: value.brief || null,
    batch: value.batch || null,
    generatedItems: Array.isArray(value.generatedItems) ? value.generatedItems : [],
    selectedItem: value.selectedItem || null,
    versions: Array.isArray(value.versions) ? value.versions : [],
    critique: value.critique && typeof value.critique === "object" ? value.critique : null,
    instruction: typeof value.instruction === "string" ? value.instruction : "",
    intent: value.intent || "initial",
    batchStartedAt: Number(value.batchStartedAt) > 0 ? Number(value.batchStartedAt) : null,
    retryIntent: value.retryIntent || null,
    error: value.error || "",
    referenceIds: Array.isArray(value.referenceIds) ? value.referenceIds.filter((id) => typeof id === "string") : [],
    referenceRoles: Array.isArray(value.referenceRoles) ? value.referenceRoles : [],
    deliveredBatchIds: Array.isArray(value.deliveredBatchIds) ? value.deliveredBatchIds.filter((id) => typeof id === "string") : [],
    pendingRequest: value.pendingRequest?.body?.request_id && ["confirm", "retry"].includes(value.pendingRequest.kind) ? value.pendingRequest : null,
  };
}

export function resolveRecoveryView(requested, recovered = {}) {
  const view = String(requested || "start");
  if (view === "generating") return recovered.batch?.batch_id || recovered.pendingRequest ? view : "start";
  if (view === "confirm") return recovered.brief?.jobs?.length ? view : "start";
  if (["refine", "compare", "export"].includes(view)) return recovered.selectedItem?.id ? view : "start";
  if (view === "candidates") return recovered.generatedItems?.length ? view : "start";
  if (view === "error") return recovered.brief?.jobs?.length || recovered.retryIntent ? view : "start";
  if (["start", "library"].includes(view)) return view;
  return "start";
}

export function jumpOptionIndex(options, edge) {
  if (!options?.length) return 0;
  const order = edge === "end" ? [...options.keys()].reverse() : [...options.keys()];
  const hit = order.find((index) => !options[index]?.disabled);
  return hit ?? 0;
}

export function formatElapsed(ms) {
  const total = Math.max(0, Math.floor(Number(ms || 0) / 1000));
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
}

/** The job sent when the user asks for the next version of the selected work. */
export function buildRevisionJob({ result, instruction, workPrompt, settings, selectedItem, provider, aspect }) {
  return {
    id: `revision-${Date.now()}`,
    style: "",
    mode: "edit",
    aspect,
    profile: "edit",
    prompt: result.draft,
    draft: result.draft,
    user_prompt: workPrompt,
    provider,
    model: settings.model || selectedItem.model_requested || selectedItem.model || "",
    quality: settings.quality || selectedItem.quality_requested || selectedItem.quality || "high",
    resolution: settings.resolution || selectedItem.resolution_requested || "",
    images: result.images || [selectedItem.id],
    reference_roles: result.reference_roles || (result.images || [selectedItem.id]).map((id) => {
      const refs = selectedItem.reference_images || selectedItem.receipt?.reference_images || [];
      return (selectedItem.reference_roles || selectedItem.receipt?.reference_roles || [])[refs.indexOf(id)] || "auto";
    }),
    requirements: Array.isArray(result.requirements) && result.requirements.length ? result.requirements : [instruction],
  };
}

export function newRequestId(prefix = 'confirm') {
  return `${prefix}-${globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`}`;
}

export function updateJobDraft(brief, jobId, value, syncCandidates = false) {
  return { ...brief, request_id: undefined, jobs: (brief.jobs || []).map((job) =>
    job.id === jobId || (syncCandidates && brief.mode === 'candidates') ? { ...job, draft: value } : job) };
}

export function matchBatchOutputs(items, snapshot) {
  const library = items || [];
  const results = snapshot?.results || [];
  if (!results.length) return snapshot?.batch_id ? library.filter((item) => item.batch_id === snapshot.batch_id) : [];
  const normalize = (value) => typeof value === 'string' ? value.replace(/\\/g, '/').replace(/\/+/g, '/').replace(/(^|\/)\.\//g, '$1').replace(/\/$/, '') : '';
  const byId = new Map(library.map((item) => [normalize(item.id), item]).filter(([id]) => id));
  const roots = new Set([...byId.keys()].filter((id) => !id.startsWith('/') && id.includes('/')).map((id) => id.split('/')[0]));
  const resolveLegacy = (path) => {
    const normalized = normalize(path);
    if (!normalized) return {};
    if (byId.has(normalized)) return {item:byId.get(normalized)};
    const parts = normalized.split('/');
    const absolute = normalized.startsWith('/') || /^[a-z]:\//i.test(normalized);
    if (!absolute && parts.length > 1) return {conflict:true};
    const suffixes = absolute ? [...byId].filter(([id]) => normalized.endsWith(`/${id}`)).sort(([left], [right]) => right.length - left.length) : [];
    if (suffixes.length) return {item:suffixes[0][1]};
    // A path naming a known library directory must not resolve to another directory.
    if (parts.slice(0, -1).some((part) => roots.has(part))) return {conflict:true};
    const basename = parts.at(-1);
    const matches = [...byId].filter(([id]) => id.split('/').at(-1) === basename);
    return matches.length === 1 ? {item:matches[0][1]} : {};
  };
  const matched = [];
  const seen = new Set();
  for (const row of results) {
    let item;
    if (Object.prototype.hasOwnProperty.call(row, 'image_id')) {
      // A canonical null means the result is outside the library, not a legacy payload.
      item = byId.get(normalize(row.image_id));
    } else {
      const paths = [row.image, row.saved_image].filter((value) => typeof value === 'string' && value);
      const resolved = paths.map(resolveLegacy);
      const candidates = new Map(resolved.filter((match) => match.item).map((match) => [match.item.id, match.item]));
      if (!resolved.some((match) => match.conflict) && candidates.size === 1) item = candidates.values().next().value;
    }
    if (item && !seen.has(item.id)) {
      matched.push(item);
      seen.add(item.id);
    }
  }
  return matched;
}

export function validateBriefCapabilities(brief, models) {
  for (const job of brief?.jobs || []) {
    const caps = (models || []).find((row) => row.provider === job.provider && (row.model === job.model || row.aliases?.includes(job.model)));
    if (!caps) return '所选模型的能力尚未读取，请重新检查通路后再确认。';
    const refs = (job.images || []).length + (job.chain_prev ? 1 : 0);
    if (Number.isInteger(caps.max_reference_images) && refs > caps.max_reference_images) return `任务 ${job.id} 的参考图共 ${refs} 张（含系列上一张），该模型最多 ${caps.max_reference_images} 张。请减少参考后重新整理。`;
    if (Number.isInteger(caps.max_outputs_per_call) && caps.max_outputs_per_call < 1) return '所选模型未声明可用的图片输出能力。';
  }
  return '';
}

export function removeJobReference(brief, jobId, index) {
  return {...brief, jobs:(brief.jobs || []).map((job) => {
    if (job.id !== jobId) return job;
    const images = (job.images || []).filter((_id, i) => i !== index);
    const roles = (job.images || []).map((_id,i) => job.reference_roles?.[i] || 'auto').filter((_role,i) => i !== index);
    const descriptions = {auto:'按画面描述使用参考，不自动将参考人物带入画面。',identity:'只参考人物身份；如描述要求无人物，则不将人物带入画面。',style:'只参考视觉风格、色彩和质感，不要求参考人物入画。',layout:'只参考构图和版式，不要求参考人物入画。',product:'参考产品外形与细节，不要求参考人物入画。'};
    // Remove only exact compiler-owned notes. Free edits after a note are user text.
    const compiledNotes = [...Object.values(descriptions), '只参考人物身份，保持同一张脸和气质。', '无人物要求优先，不将参考人物带入画面。', '肖像要求：保持参考人物同一张脸和气质。'];
    const escapedNotes = compiledNotes.map((note) => note.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
    const base = String(job.draft ?? job.prompt ?? '').replace(new RegExp(`参考图 \\d+：(?:${escapedNotes.join('|')})`, 'g'), '').trim();
    const requirements = [job.requirements,brief.requirements].flatMap((value) => Array.isArray(value) ? value : []);
    const intent = [base,job.user_prompt,job.base_draft,...requirements].filter((value) => typeof value === 'string').join('\n');
    const noPeople = /(?:不要|不需要|不画|不含|没有|不出现|禁止)(?:出现|添加|加入|画出|任何|\s)*(?:人物|人像|人脸|人(?![机工生造]))|无(?:人物|人像|人脸)|无人(?!机|驾驶)|no\s+(?:people|persons?|humans?)|without\s+(?:people|persons?|humans?)/i.test(intent);
    const sentRoles = [...(job.chain_prev ? ['auto'] : []),...roles];
    const portrait = !noPeople && (roles.includes('identity') || /肖像|人像|形象照|写真|她的?(?:脸|人脸)|他的?(?:脸|人脸)|保留.{0,6}(?:人脸|面容)|portrait|same\s+(?:face|person)/i.test(intent));
    const notes = sentRoles.map((role,i) => {
      const description = role === 'identity' && noPeople ? '无人物要求优先，不将参考人物带入画面。'
        : role === 'auto' && portrait ? '肖像要求：保持参考人物同一张脸和气质。'
        : descriptions[role] || descriptions.auto;
      return `参考图 ${i+1}：${description}`;
    });
    const revisionAt = base.indexOf('\n修改要求：\n');
    const description = revisionAt < 0 ? base : base.slice(0,revisionAt).trimEnd();
    const revisionBlock = revisionAt < 0 ? '' : base.slice(revisionAt);
    const draft = [description,...notes].filter(Boolean).join(' ') + revisionBlock;
    return {...job,images,reference_roles:roles,draft};
  })};
}


/** Delivery identity is independent of connection retries and result ancestry. */
export function completionDeliveryPlan(snapshot, context) {
  const id = snapshot?.batch_id;
  if (!isCurrentBatchSnapshot(snapshot, context.currentBatchId)) return 'stale';
  const visible = [context.selectedItem, ...(context.versions || []), ...(context.generatedItems || [])];
  const delivered = (context.deliveredBatchIds || []).includes(id) || visible.some((item) => item?.batch_id === id);
  if (delivered) return 'replay';
  return context.view === 'generating' ? 'present' : 'pending';
}


export function isCurrentBatchSnapshot(snapshot, currentBatchId) {
  return Boolean(snapshot?.batch_id && snapshot.batch_id === currentBatchId);
}

/** Recover ancestry before overlaying the actual fresh library and output rows. */
export function completionVersionChain({versions = [], selectedItem, libraryItems = [], outputs = []}, selected) {
  const canonical = (id) => typeof id === 'string' ? id.replace(/\\/g, '/').replace(/(^|\/)\.\//g, '$1').replace(/\/+/g, '/').replace(/\/$/, '') : '';
  const rows = new Map();
  for (const item of [...versions, selectedItem, ...libraryItems, ...outputs]) {
    const id = canonical(item?.id);
    if (id) rows.set(id, {...item, id, parent:item.parent ? canonical(item.parent) : item.parent});
  }
  return buildVersionChain([...rows.values()], rows.get(canonical(selected?.id)));
}
