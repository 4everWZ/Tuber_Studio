# LoRA 视觉适配器挂载与训练指南

本指南说明如何在工作站图片网关（`omni-image-engine` / `FLUX.2-klein`）中挂载角色或服装 LoRA 适配器，并在 CueHatch Studio 衣橱面板中配置绑定与回退策略。

---

## 1. 目录布局与 `adapter.json` 清单

工作站图片 Worker 通过环境变量 `OMNI_IMAGE_ADAPTERS_DIR` 指定 LoRA 适配器根目录。每个适配器占据一个独立子目录，目录名必须与 `adapter.json` 中的 `id` 保持一致（仅允许字母、数字、`.`, `_`, `-`）：

```text
<OMNI_IMAGE_ADAPTERS_DIR>/
├── whale_chibi_maid/
│   ├── adapter.json
│   └── weights.safetensors
└── whale_mature_casual/
    ├── adapter.json
    └── weights.safetensors
```

> **安全边界**：工作站 Worker 会校验所有路径与符号链接，拒绝路径穿越（`..`）以及指向 `OMNI_IMAGE_ADAPTERS_DIR` 外部的 symlink/junction。

### `adapter.json` 字段说明

```json
{
  "id": "whale_chibi_maid",
  "base_model": "FLUX.2-klein",
  "weights_file": "weights.safetensors",
  "default_scale": 0.85,
  "supports_reference_image": true,
  "trigger_words": ["whale_chibi", "navy_maid_dress"],
  "recommended_sizes": ["1024x1024", "896x1152"],
  "notes": "大肥鱼 Q 版女仆装 LoRA，建议配合参考图使用。"
}
```

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `string` | 唯一适配器标识，与子目录名一致 |
| `base_model` | `string` | 兼容的基座模型标识（如 `FLUX.2-klein`）；不匹配时网关会标记 `compatible: false` |
| `weights_file` | `string` | 相对当前目录的 `.safetensors` 权重文件名 |
| `default_scale` | `float` | 推荐权重，须满足 `0.0 < scale <= 1.5` |
| `supports_reference_image` | `bool` | 该 LoRA 是否适合同时叠加工作站参考图（图生图/视觉锚定） |
| `trigger_words` | `string[]` | 触发词列表；生图时会自动前置注入提示词 |
| `recommended_sizes` | `string[]` | 推荐输出分辨率（需属于网关 `supported_sizes`） |
| `notes` | `string` | 展示在运维/衣橱端的备注说明 |

---

## 2. 网关能力探测与零配置回退

1. **能力查询**：CueHatch Studio 的 `OmniGatewayImageBackend` 通过 `GET /v1/images/capabilities` 读取当前工作站实际支持的尺寸（`supported_sizes`）与已挂载的适配器清单（`adapters`）。
2. **老版本兼容**：若工作站网关尚未升级（`GET /v1/images/capabilities` 返回 `404`），后端会自动降级合成为 `FLUX.2-klein` / `1024x1024` / `0 个适配器` 的兼容能力集。
3. **透明回退**：
   - 在 **角色工作室 → 形象与衣橱** 中为造型绑定了某个 `adapter_id`，但该适配器尚未挂载、已被卸载或 `compatible == false` 时，系统**不会报错阻塞生图**，而是通过 `EmbodimentService.resolve_visual_binding()` 自动透明回退到 `reference_only`（使用当前造型的参考图或默认参考图）。
   - 如果需要纯参考图生图，无需准备任何 LoRA 文件，保持「不使用 LoRA」即可。

---

## 3. `reference_mode` 绑定模式说明

在衣橱的每套造型中，可单独设置 `reference_mode`：

| 模式 | 行为说明 | 适用场景 |
| --- | --- | --- |
| `auto`（默认） | 若挂载且兼容该 LoRA：当 `supports_reference_image=true` 且有参考图时采用 `lora_plus_reference`；否则采用 `lora_only`。未挂载时自动回退 `reference_only`。 | 绝大多数角色与服装 LoRA 的推荐默认值 |
| `reference_only` | 强制忽略配置的 LoRA，仅使用参考图生图。 | 临时验证基础参考图效果或排查 LoRA 权重问题 |
| `lora_only` | 仅加载 LoRA 与触发词，不附带参考图（`reference_image_base64` 省略）。 | 高自由度构图/视角，避免参考图构图强约束 |
| `lora_plus_reference` | 同时启用 LoRA 权重与参考图（要求网关支持参考图且本地有可用参考图）。 | 需要极高五官、服饰细节一致性时使用 |

---

## 4. 身份特征 vs 服装造型解耦训练建议（Q 版 / 成女）

为了避免同一角色的 LoRA 出现「换衣即崩脸」或「形态混串」，建议将数据与适配器按 **角色基座身份** 与 **可换装服装** 两层解耦：

1. **分形态建数据集（`q` vs `mature`）**：
   - Q 版（2–3 头身圆润比例）与成女版（高挑比例、独立腿部与后置鲸尾轮廓）的解剖比例差异大，**强烈建议分别训练独立 LoRA**（例如 `whale_q_base` 与 `whale_mature_base`），不要混在同一套权重中。
2. **标注规范（Captioning）**：
   - 将固定身体特征（发色渐变、瞳色、鱼鳍耳、鲸尾形状）归入角色身份触发词。
   - 将服装、鞋袜、配饰描述写为可替换的普通描述词或独立的服装 LoRA 触发词，避免把默认女仆装/常服死锁进角色身份触发词中。
3. **多分辨率桶（Multi-Aspect Bucketing）**：
   - 配合网关已支持的宽高比桶训练与标注：`1024x1024`（1:1 头像与表情）、`896x1152`（3:4 竖版动态与日报插画）、`1344x768`（16:9 视频插画）。
   - 表情/反应贴纸类素材建议在白底或纯色背景样本上加强训练，并与 `1:1` 尺寸配套。
4. **验证与上线**：
   - 将导出的 `.safetensors` 与 `adapter.json` 放入工作站 `OMNI_IMAGE_ADAPTERS_DIR/<id>/` 后，重启或刷新图片 Worker 即可通过 `GET /v1/images/capabilities` 被工作室自动发现；在「形象与衣橱」页面选择对应造型测试不同 `adapter_scale`（推荐 `0.75–0.95`）与 `reference_mode`。
