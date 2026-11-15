import { useEffect, useState } from "react";
import { ArrowLeft, Check, DownloadSimple } from "@phosphor-icons/react";
import { Header } from "../components/Header.jsx";
import { StageLabel } from "../components/StageLabel.jsx";
import { FocusGrid } from "../components/FocusGrid.jsx";
import { TechSelect } from "../components/TechSelect.jsx";
import { apiAssetUrl, exportArtifact } from "../studio-api.js";
import { buildExportRequest, exportFileName } from "../export-utils.js";

const PRESETS = { "原始尺寸": null, "小红书 3:4": [1200,1600], "封面 16:9": [1600,900], "方图 1:1": [1200,1200], "自定义尺寸": null };
const OPTIONS = { format: [{value:'png',label:'PNG'},{value:'jpeg',label:'JPEG'},{value:'webp',label:'WebP'}], fit: [{value:'contain',label:'完整保留 · 留边'},{value:'cover',label:'铺满 · 裁切'}] };

export function ExportView({ onExported, item, onBack, onLibrary, ready, backendState, fixture }) {
  const [preset, setPreset] = useState("原始尺寸");
  const [values, setValues] = useState({width:item.actual_width || 1600,height:item.actual_height || 900,format:'png',fit:'contain',background:'transparent',quality:92,focus_x:0.5,focus_y:0.5});
  const [exporting, setExporting] = useState(false);
  const [message, setMessage] = useState("");
  const [failed, setFailed] = useState(false);
  const [exported, setExported] = useState(null);
  const [viewport, setViewport] = useState({ width: window.innerWidth, height: window.innerHeight });
  const original = preset === '原始尺寸';
  const ratio = Number(values.width) / Number(values.height);
  const sourceRatio = item.actual_width && item.actual_height ? item.actual_width / item.actual_height : Number(String(item.aspect_ratio || '16:9').split(':')[0]) / Number(String(item.aspect_ratio || '16:9').split(':')[1]);
  const previewRatio = original ? sourceRatio : Number.isFinite(ratio) && ratio > 0 ? ratio : sourceRatio;
  const availableWidth = Math.max(220, viewport.width <= 900 ? viewport.width - 56 : viewport.width - 446);
  const availableHeight = Math.max(220, viewport.width <= 900 ? viewport.height * 0.52 - 56 : viewport.height - 124);
  const previewWidth = Math.floor(Math.min(availableWidth, availableHeight * previewRatio));
  const previewHeight = Math.floor(previewWidth / previewRatio);
  useEffect(() => { const onResize = () => setViewport({ width: window.innerWidth, height: window.innerHeight }); window.addEventListener("resize", onResize); return () => window.removeEventListener("resize", onResize); }, []);
  function update(key, value) { setValues((current) => ({...current,[key]:value})); setExported(null); setMessage(''); }
  function choosePreset(value) { setPreset(value); setExported(null); setMessage(''); if (PRESETS[value]) setValues((current) => ({...current,width:PRESETS[value][0],height:PRESETS[value][1]})); }
  function triggerDownload(target, name) { const link = document.createElement('a'); link.href = apiAssetUrl(target.url || target.id); link.download = name || target.name || exportFileName(target); link.click(); }
  async function download() {
    if (original) { triggerDownload(item); return; }
    setExporting(true); setMessage(''); setFailed(false);
    try {
      const payload = await exportArtifact(buildExportRequest(item, values));
      setExported(payload.item); onExported?.(payload.item); triggerDownload(payload.item);
      setMessage(`已处理并登记到素材库：${payload.item.actual_width || values.width} × ${payload.item.actual_height || values.height} · ${payload.item.actual_mime || values.format}。未调用模型。`);
    } catch (cause) { setFailed(true); setMessage(`导出失败：${cause.message}`); }
    finally { setExporting(false); }
  }
  return (
    <main className="studio-view export-view" data-view="export">
      <Header onHome={onBack} onLibrary={onLibrary} ready={ready} backendState={backendState} fixture={fixture} compact />
      <section className="export-stage"><div className="export-preview"><div className="export-crop" style={{ aspectRatio: previewRatio, width: previewWidth, height: previewHeight, background: original || values.background === 'transparent' ? undefined : values.background }}><img src={apiAssetUrl(item?.url || item?.id)} alt={`导出预览，${preset}`} style={{objectFit: original ? 'contain' : values.fit,objectPosition:`${values.focus_x * 100}% ${values.focus_y * 100}%`}} /></div></div>
        <aside className="export-panel"><button className="icon-text-button" type="button" onClick={onBack}><ArrowLeft size={18} aria-hidden="true" />返回精修</button><StageLabel>EXPORT 05</StageLabel><h1>定稿导出</h1><p>原图和生成记录保留在本机。尺寸处理只在本地进行，不消耗模型额度。</p>
          <div className="format-list" role="group" aria-label="导出用途">{Object.keys(PRESETS).map((value) => <button key={value} type="button" className={preset === value ? "active" : ""} aria-pressed={preset === value} onClick={() => choosePreset(value)} disabled={exporting}><span>{value}</span>{preset === value && <Check size={18} aria-hidden="true" />}</button>)}</div>
          {!original && <><div className="export-fields">
            <label>宽度（像素）<input type="number" min="1" max="16384" value={values.width} onChange={(event) => {setPreset('自定义尺寸');update('width',event.target.value);}} disabled={exporting} /></label>
            <label>高度（像素）<input type="number" min="1" max="16384" value={values.height} onChange={(event) => {setPreset('自定义尺寸');update('height',event.target.value);}} disabled={exporting} /></label>
            <TechSelect label="文件格式" value={values.format} options={OPTIONS.format} onChange={(value) => update('format',value)} disabled={exporting} />
            <TechSelect label="适配方式" value={values.fit} options={OPTIONS.fit} onChange={(value) => update('fit',value)} disabled={exporting} />
            <label>背景（transparent 或 #RRGGBB）<input value={values.background} onChange={(event) => update('background',event.target.value)} disabled={exporting} /></label>
            <label>质量（1–100）<input type="number" min="1" max="100" value={values.quality} onChange={(event) => update('quality',event.target.value)} disabled={exporting} /></label>
          </div>{values.format === 'jpeg' && values.background === 'transparent' && <p>JPEG 不支持透明，留边会使用白底。</p>}
          {values.fit === 'cover' && <div className="focus-block"><span>裁切焦点 · 预览会跟着变</span><FocusGrid value={{x:values.focus_x,y:values.focus_y}} onChange={(focus) => {update('focus_x',focus.x);update('focus_y',focus.y);}} disabled={exporting} /><div className="export-fields"><label>水平焦点（0–1）<input type="number" min="0" max="1" step="0.01" value={values.focus_x} onChange={(event) => update('focus_x',event.target.value)} /></label><label>垂直焦点（0–1）<input type="number" min="0" max="1" step="0.01" value={values.focus_y} onChange={(event) => update('focus_y',event.target.value)} /></label></div></div>}</>}
          {message && <p className={failed ? "export-error" : "export-message"} role="status">{message}</p>}
          {exported && <a className="export-original" href={apiAssetUrl(exported.url || exported.id)} download={exported.name}>下载已登记的导出文件</a>}
          <button className="primary-action export-button" type="button" onClick={download} disabled={exporting}><DownloadSimple size={19} aria-hidden="true" />{exporting ? "正在导出…" : original ? '下载原图' : `导出 ${values.width} × ${values.height} · ${values.format.toUpperCase()}`}</button>
          {!original && <a className="export-original" href={apiAssetUrl(item.url || item.id)} download={item.name}>直接下载原图</a>}
        </aside>
      </section>
    </main>
  );
}
