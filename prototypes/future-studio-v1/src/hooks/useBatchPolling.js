import { useEffect, useRef } from "react";
import { getBatch } from "../studio-api.js";

/** Network failures only pause polling. A failed connection is never a failed job. */
export function useBatchPolling({ batch, intent, pollEpoch = 0, onSnapshot, resolveOutputs, onDone, onFail, onDisconnect }) {
  const completed = useRef(new Set());
  useEffect(() => {
    if (!batch?.batch_id) return undefined;
    const terminal = ['done','partial','failed','interrupted'];
    const key = `${batch.batch_id}:${batch.status}`;
    if (terminal.includes(batch.status) && completed.current.has(key)) return undefined;
    let cancelled = false;
    let timer;
    async function finish(snapshot) {
      const outputs = await resolveOutputs(snapshot);
      if (cancelled) return;
      completed.current.add(`${snapshot.batch_id}:${snapshot.status}`);
      onSnapshot(snapshot);
      if (outputs.length || snapshot.status === 'done') onDone(snapshot, outputs);
      else onFail(new Error(snapshot.error || snapshot.jobs?.map((job) => job.error).find(Boolean) || '生成任务未完成'), snapshot);
    }
    async function poll() {
      try {
        const snapshot = terminal.includes(batch.status) ? batch : await getBatch(batch.batch_id);
        if (cancelled) return;
        if (terminal.includes(snapshot.status)) { await finish(snapshot); return; }
        onSnapshot(snapshot);
        timer = window.setTimeout(poll, 1200);
      } catch (cause) { if (!cancelled) onDisconnect(cause); }
    }
    timer = window.setTimeout(poll, terminal.includes(batch.status) ? 0 : 600);
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [batch?.batch_id, batch?.status, intent, pollEpoch]);
}
