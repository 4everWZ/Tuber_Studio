import { describe, expect, it } from "vitest";
import { callUse } from "./guardCall";

describe("callUse", () => {
  it("watches a call without notes and keeps the correction payload separate", () => {
    const call_use = { ids: [], stamp: "a".repeat(64), world_stamp: "b".repeat(64) };
    expect(callUse({ call_use, memory_use: null })).toEqual(call_use);
    const memory_use = { ids: [2], stamp: "c".repeat(64) };
    expect(callUse({ call_use, memory_use })).toEqual(call_use);
    expect(memory_use).not.toHaveProperty("world_stamp");
  });

  it("keeps old inherited tickets working and temporary calls untracked", () => {
    const memory_use = { ids: [3], stamp: "d".repeat(64) };
    const topic_source = { turn_id: "source" };
    expect(callUse({ memory_use, topic_source })).toEqual({ ...memory_use, topic_source });
    expect(callUse({ memory_use })).toEqual(memory_use);
    expect(callUse({ memory_use: null, call_use: null })).toBeNull();
  });
});
