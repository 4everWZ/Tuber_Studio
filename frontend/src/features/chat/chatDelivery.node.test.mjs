import assert from "node:assert/strict";
import { test } from "node:test";
import { isCompletedChatDelivery } from "./chatDelivery.ts";

test("only confirmed structured completion triggers the Pet success activity", () => {
  const delivery = (status) => ({ request_id: "fixture", card: { data: { status } } });
  assert.equal(isCompletedChatDelivery(delivery("completed")), true);
  assert.equal(isCompletedChatDelivery(delivery("awaiting_approval")), false);
  assert.equal(isCompletedChatDelivery(delivery("failed")), false);
  assert.equal(isCompletedChatDelivery(delivery("rejected")), false);
  assert.equal(isCompletedChatDelivery({ request_id: "fixture" }), false);
  assert.equal(isCompletedChatDelivery({ request_id: "fixture", reply_text: "Task completed" }), false);
  assert.equal(isCompletedChatDelivery({ ...delivery("completed"), stopped: true }), false);
  const receipt = { task_id: "task-fixture", revision: 1, status: "completed" };
  assert.equal(isCompletedChatDelivery({ request_id: "fixture", task_delivery: receipt }), true);
  assert.equal(isCompletedChatDelivery({ ...delivery("failed"), task_delivery: receipt }), false);
  assert.equal(isCompletedChatDelivery({
    ...delivery("completed"),
    task_delivery: { ...receipt, status: "rejected" },
  }), false);
  assert.equal(isCompletedChatDelivery({ card: delivery("completed").card }), false);
});
