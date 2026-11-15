const MIME_SUFFIX = {
  "image/png": ".png",
  "image/jpeg": ".jpg",
  "image/webp": ".webp",
  "image/gif": ".gif",
};

function sourceSuffix(item = {}) {
  const fromMime = MIME_SUFFIX[String(item.actual_mime || "").toLowerCase()];
  if (fromMime) return fromMime;
  const match = String(item.name || "").toLowerCase().match(/\.(png|jpe?g|webp|gif)$/);
  if (!match) return ".png";
  return match[1] === "jpeg" ? ".jpg" : `.${match[1]}`;
}

export function exportFileName(item = {}, format = "原始尺寸") {
  const base = String(item.name || "local-studio").replace(/\.[^.]+$/, "") || "local-studio";
  const label = String(format || "原始尺寸").trim().replace(/[\s:/]+/g, "-");
  const suffix = format === "原始尺寸" ? sourceSuffix(item) : ".jpg";
  return `${base}-${label}${suffix}`;
}

/**
 * Source rectangle for a target ratio, anchored on a focus point.
 * `focus` is {x, y} in [0, 1]; {0.5, 0.5} keeps the old centred crop.
 */
export function cropRectForFocus(naturalWidth, naturalHeight, targetRatio, focus = { x: 0.5, y: 0.5 }) {
  let sw = naturalWidth;
  let sh = naturalHeight;
  const current = naturalWidth / naturalHeight;
  if (current > targetRatio) sw = Math.round(naturalHeight * targetRatio);
  else if (current < targetRatio) sh = Math.round(naturalWidth / targetRatio);
  const fx = Math.min(1, Math.max(0, Number(focus?.x ?? 0.5)));
  const fy = Math.min(1, Math.max(0, Number(focus?.y ?? 0.5)));
  return { sx: Math.round((naturalWidth - sw) * fx), sy: Math.round((naturalHeight - sh) * fy), sw, sh };
}

/** Validate exact, deterministic local processing without touching the source. */
export function buildExportRequest(item, values) {
  const width = Number(values.width), height = Number(values.height);
  if (![width, height].every((value) => Number.isInteger(value) && value >= 1 && value <= 16384) || width * height > 40000000) throw new Error('尺寸须为 1–16384 的整数，总像素不超过 4000 万。');
  if (!['png','jpeg','webp'].includes(values.format) || !['contain','cover'].includes(values.fit)) throw new Error('请选择支持的格式和适配方式。');
  if (!/^(transparent|#[0-9a-f]{6})$/i.test(values.background)) throw new Error('背景须为 transparent 或 #RRGGBB。');
  const quality = Number(values.quality ?? 92);
  const focus_x = Number(values.focus_x ?? 0.5), focus_y = Number(values.focus_y ?? 0.5);
  if (!Number.isInteger(quality) || quality < 1 || quality > 100 || ![focus_x,focus_y].every((v) => Number.isFinite(v) && v >= 0 && v <= 1)) throw new Error('质量须为 1–100，焦点须在 0–1 之间。');
  return {image:item.id,width,height,format:values.format,fit:values.fit,background:values.background,quality,focus_x,focus_y};
}
