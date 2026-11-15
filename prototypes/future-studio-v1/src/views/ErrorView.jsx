import { WarningCircle } from "@phosphor-icons/react";
import { RetryBatchControl } from "../components/RetryBatchControl.jsx";
import { Header } from "../components/Header.jsx";
import { StageLabel } from "../components/StageLabel.jsx";

export function ErrorView({ batch, onRetryIncomplete, error, onRetry, onBack, onLibrary, ready, fixture, loading }) {
  return (
    <main className="studio-view error-view" data-view="error"><Header onHome={onBack} onLibrary={onLibrary} ready={ready} fixture={fixture} /><section className="error-core"><WarningCircle size={42} weight="light" aria-hidden="true" /><StageLabel>GENERATION PAUSED</StageLabel><h1>这一步没有成功</h1><p>{error || "连接中断。你的描述和设置都还保留着。"}</p><RetryBatchControl key={batch?.batch_id} batch={batch} onRetry={onRetryIncomplete} disabled={loading} /><div>{!batch && <button className="primary-action" type="button" onClick={onRetry} disabled={loading}>{loading ? "正在重试…" : "重试"}</button>}<button className="secondary-action" type="button" onClick={onBack} disabled={loading}>返回修改</button></div></section></main>
  );
}
