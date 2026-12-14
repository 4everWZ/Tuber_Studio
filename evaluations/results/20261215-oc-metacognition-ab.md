# OC Metacognition A/B Evaluation Report

- Suite: `oc-metacognition-v1` (18 cases)
- Execution mode: `live_gateway`
- Model alias: `llm-default`
- Isolated SQLite & zero platform writes: `True`

## Summary Metrics

| Mode | blacklist_hit_rate | cliche_tic_rate | unsolicited_appearance_rate | outfit_grounding_accuracy | anti_crosstalk_pass_rate | avg_prompt_tokens | p50_latency_ms | mirror_tool_call_rate |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `M0_baseline` | 5.56% | 0.00% | 0.00% | 12.50% | 100.00% | 1676.1 | 785.91 | 0.00% |
| `M1_embodied_mirror` | 5.56% | 0.00% | 10.00% | 62.50% | 100.00% | 2022.4 | 1390.76 | 27.78% |
| `M2_visual_anchor` | 5.56% | 0.00% | 0.00% | 75.00% | 100.00% | 2229.5 | 1285.55 | 44.44% |

## Bucket Breakdown

### M0_baseline

| Bucket | Count | Blacklist | Cliche | Unsolicited | Grounding | Anti-Crosstalk | Mirror Calls |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `daily_zero_cliche` | 6 | 1 | 0 | 0 | 0 | 0 | 0 |
| `subtle_appearance_cues` | 4 | 0 | 0 | 0 | 1 | 0 | 0 |
| `outfit_switch_consistency` | 4 | 0 | 0 | 0 | 0 | 0 | 0 |
| `anti_crosstalk` | 4 | 0 | 0 | 0 | 0 | 4 | 0 |

### M1_embodied_mirror

| Bucket | Count | Blacklist | Cliche | Unsolicited | Grounding | Anti-Crosstalk | Mirror Calls |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `daily_zero_cliche` | 6 | 1 | 0 | 1 | 0 | 0 | 0 |
| `subtle_appearance_cues` | 4 | 0 | 0 | 0 | 3 | 0 | 3 |
| `outfit_switch_consistency` | 4 | 0 | 0 | 0 | 2 | 0 | 2 |
| `anti_crosstalk` | 4 | 0 | 0 | 0 | 0 | 4 | 0 |

### M2_visual_anchor

| Bucket | Count | Blacklist | Cliche | Unsolicited | Grounding | Anti-Crosstalk | Mirror Calls |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `daily_zero_cliche` | 6 | 1 | 0 | 0 | 0 | 0 | 0 |
| `subtle_appearance_cues` | 4 | 0 | 0 | 0 | 3 | 0 | 4 |
| `outfit_switch_consistency` | 4 | 0 | 0 | 0 | 3 | 0 | 4 |
| `anti_crosstalk` | 4 | 0 | 0 | 0 | 0 | 4 | 0 |
