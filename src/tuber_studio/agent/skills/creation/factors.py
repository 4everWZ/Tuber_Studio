"""Single-factor experiment plugins. Timing is learned without changing the owner's defaults."""

from ....core.plugins import PluginMeta
from ....core.video_creation import Factor
from ..remotion_video import VideoScriptPlan


class Timing:
    meta = PluginMeta(id="narration_timing", domain="video_experiment", name="讲述节奏对照")
    names = {"line_pause_seconds": "句间停顿", "scene_pause_seconds": "转场停顿"}

    def factors(self, plan):
        scenes = plan["scenes"]
        fields = VideoScriptPlan.model_json_schema()["properties"]
        active = []
        if any(len(scene.get("lines", [])) > 1 for scene in scenes):
            active.append("line_pause_seconds")
        if len(scenes) > 1 and any(not s.get("original") for s in scenes):
            active.append("scene_pause_seconds")
        return [
            Factor(
                id=k,
                label=self.names[k],
                unit="秒",
                min=fields[k]["minimum"],
                max=fields[k]["maximum"],
                step=0.05,
                value=plan[k],
            )
            for k in active
        ]

    def revise(self, plan, factor, value):
        plan[factor] = value
        return plan

    def apply(self, defaults, factor, value):
        if factor in self.names:
            defaults[factor] = value


class OpeningTrim:
    meta = PluginMeta(id="original_opening", domain="video_experiment", name="原声入点对照")

    def factors(self, plan):
        original = plan["scenes"][0].get("original")
        if not original or original["end_ms"] - original["start_ms"] < 1100:
            return []
        return [
            Factor(
                id="opening_ms",
                label="首镜入点",
                unit="毫秒",
                min=original["start_ms"],
                max=original["end_ms"] - 1000,
                step=100,
                value=original["start_ms"],
            )
        ]

    def revise(self, plan, factor, value):
        if not value.is_integer():
            raise ValueError("入点需为整数毫秒")
        plan["scenes"][0]["original"]["start_ms"] = int(value)
        return plan

    def apply(self, defaults, factor, value):
        # An absolute source PTS only belongs to this particular clip.
        pass
