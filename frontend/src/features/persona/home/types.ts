import type { components } from "@/shared/api/schema";

type Schema = components["schemas"];
export type Room = Schema["HomeView"];
export type Scene = Schema["HomeScene"];
export type Item = Schema["HomeItem"];
export type Action = Schema["HomeAction"];
export type Grant = Schema["HomePermission"];
export type Lens = "wide" | "desk" | "detail";
export type Camera = { lens: Lens; yaw: number; pitch: number };
export const initialCamera: Camera = { lens: "wide", yaw: 0, pitch: 0 };
export const purposes = { live: "直播", dynamic: "动态", video: "视频" } as const;
export const lenses = { wide: "全景", desk: "平视", detail: "近景" } as const;
