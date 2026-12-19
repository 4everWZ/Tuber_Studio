import { useEffect, useState } from "react";
import { apiGet } from "@/shared/api/client";
import {
  draftChannels, draftDispositionPath, draftDispositionReasons, draftHref, draftStorageLabels,
  type DraftChannel, type DraftDisposition,
} from "@/shared/operations/draftDispositions";

export function DraftDispositionNotice({ channel, id, updatedAt }: { channel: DraftChannel; id: string | number; updatedAt?: number }) {
  const [value, setValue] = useState<DraftDisposition | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    setValue(null);
    void apiGet(draftDispositionPath, { pathParams: { channel, identity: String(id) }, signal: controller.signal })
      .then((result) => { if (!controller.signal.aborted) setValue(result); })
      .catch(() => { /* Existing detail retains the authoritative status and reason. */ });
    return () => controller.abort();
  }, [channel, id, updatedAt]);
  if (!value?.retired_at) return null;
  return <p className="hint">
    {draftDispositionReasons[value.reason] || value.reason}{" · "}{draftStorageLabels[value.storage]}
    {value.replacement_channel && value.replacement_id && <>{" · "}沿用 <a href={draftHref(value.replacement_channel, value.replacement_id)}>{draftChannels[value.replacement_channel]} #{value.replacement_id}</a></>}
  </p>;
}
