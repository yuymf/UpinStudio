#!/usr/bin/env python3
"""
gates.py — 运镜实测对账门 + 枚举校验 + 节奏曲线提示

移植自 reelbench-skills（Apache-2.0）
  上游：https://github.com/eternityspring/reelbench-skills
  文件：skills/video-shots/scripts/video-shots.mjs 的 validate（motion 门 /
        category-evidence 门 / rhythm 三条提示）
  commit：0d2743ade386195caeb6d156da2810cdf6e35a03
  上游版权：见同目录 LICENSE / NOTICE
本地改动：改成返回结构化结果（上游是拼人话字符串 + 退出码）；降级动作由调用方
          落库（上游只是拦着不让你过）。门只拦一个方向这条规则一字未改。

为什么门只拦一个方向
--------------------
`strong` 类运镜（推/拉/摇/移/跟/环绕/甩/旋转/航拍/剧烈晃动）**必然**让整幅画面
移动，实测接近 0 就一定是判错了 —— 这个方向没有误拦。
反方向不拦：固定机位前面有人跳舞，帧间差一样会爆；而且实测过「机位固定 + 主体
横移」能到 2.7，照样过门，这是帧差法的固有盲区，不是 bug。
所以 `still` 声称 + 实测偏高 = 只提示，保留原标注。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import motion as M
from . import taxonomy as T

# 门的动作
ACTION_PASS = "pass"
ACTION_DOWNGRADE = "downgrade"   # 拒绝原标注并按规则降级
ACTION_WARN = "warn"             # 保留原标注，打警告
ACTION_SKIP = "skip"             # 不查（短镜 / 未标 / 未知运镜）


@dataclass
class GateResult:
    ok: bool
    camera: str | None
    action: str
    messages: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"ok": self.ok, "camera": self.camera, "action": self.action,
                "messages": list(self.messages)}


def check_camera(camera: str | None,
                 motion_value: float | None,
                 duration: float | None,
                 thresholds: dict) -> GateResult:
    """运镜实测对账。返回是否放行、最终该写什么运镜、以及人话日志。"""
    if not camera:
        return GateResult(True, camera, ACTION_SKIP, ["未标运镜，跳过"])

    cls = T.motion_class_of(camera)
    if cls is None:
        return GateResult(False, camera, ACTION_DOWNGRADE,
                          [f"运镜 {camera!r} 不在词表里 —— 拒绝入库"])

    if motion_value is None or duration is None:
        return GateResult(True, camera, ACTION_SKIP,
                          [f"实测运动量缺失（motion_value=None）—— 不设门，标注原样保留"])

    band = M.band_of(motion_value, duration, thresholds)
    if band == M.BAND_UNVERIFIED:
        return GateResult(True, camera, ACTION_SKIP,
                          [f"镜长 {float(duration):.2f}s < {thresholds['min_shot_seconds']}s："
                           f"采样点太少，运动量 {motion_value} 不稳，门不查（原标注保留）"])

    name = T.zh_of(T.KIND_CAMERA, camera)
    still_max = float(thresholds["still_max"])
    strong_min = float(thresholds["strong_min"])

    if cls == "strong" and motion_value < still_max:
        # 唯一会拦的方向：声称整幅画面在动，实测几乎没动。
        return GateResult(
            False, "static", ACTION_DOWNGRADE,
            [f"REJECT 运镜={camera}（{name}，strong 档）但实测帧间变化只有 "
             f"{motion_value} < {still_max} —— 整幅画面没动，判错了",
             f"→ 已降级为 static（原标注 {camera!r} 记入 tags.camera_rejected）"],
        )

    if cls == "still" and motion_value >= strong_min:
        return GateResult(
            True, camera, ACTION_WARN,
            [f"WARN 运镜=static（固定）但实测帧间变化 {motion_value} ≥ {strong_min} —— "
             f"若是主体在动就对；若机位真的动了要改运镜。原标注保留"],
        )

    return GateResult(True, camera, ACTION_PASS,
                      [f"运镜={camera}（{cls} 档）实测 {motion_value} —— 对账通过"])


# ---------------------------------------------------------------- 枚举校验
TAG_KINDS = (
    (T.KIND_SHOT_SCALE, "shot_scale"),
    (T.KIND_CATEGORY, "category"),
    (T.KIND_CAMERA, "camera"),
    (T.KIND_RHYTHM, "rhythm"),
    (T.KIND_TRANSITION, "transition_in"),
    (T.KIND_SUBJECT_CLASS, "subject_class"),
    (T.KIND_SUBJECT_SUBCLASS, "subject_subclass"),
    (T.KIND_MEDIA_TYPE, "media_type"),
)


def validate_tags(tags: dict | None) -> list[str]:
    """校验 shots.tags 里的受控字段。返回错误列表（空 = 合法）。

    DB 层还有 trigger 兜底（schema/003），这里是入库前的第一道，好处是能给出
    「合法值有哪些」的提示。
    """
    if not tags:
        return []
    errors: list[str] = []
    for kind, key in TAG_KINDS:
        if key not in tags:
            continue
        value = tags.get(key)
        if not T.is_valid(kind, value):
            errors.append(f"{key}={value!r} 不在词表里（可选：{', '.join(T.values_of(kind))}）")
    return errors


def check_category_evidence(tags: dict | None) -> list[str]:
    """类别要有证据：说对话就得有台词，说字卡就得有画面文字，说空镜就不能有主体。"""
    if not tags:
        return []
    category = tags.get("category")
    need = T.SHOT_CATEGORIES.get(category or "", {}).get("evidence")
    if not need:
        return []
    subjects = tags.get("subjects") or []
    if need == "audio" and not str(tags.get("audio") or "").strip():
        return [f"类别 dialogue 却没记台词（audio 空）"]
    if need == "onscreenText" and not str(tags.get("onscreen_text") or "").strip():
        return [f"类别 text-card 却没记画面文字（onscreen_text 空）"]
    if need == "subjects" and not subjects:
        return [f"类别 reaction 却没写是谁在反应（subjects 空）"]
    if need == "no-subjects" and subjects:
        return [f"类别 empty 却写了主体 {subjects}"]
    return []


def check_vague(text: str | None) -> list[str]:
    """空话词表：画面描述/节奏理由里出现这些词 = 不可核对。"""
    if not text:
        return []
    s = str(text)
    hits = [w for w in T.VAGUE_WORDS if w in s]
    low = s.lower()
    hits += [w for w in T.VAGUE_WORDS_EN if w in low]
    return hits


# ---------------------------------------------------------------- 节奏
def check_rhythm_coverage(roles: list[str | None]) -> tuple[bool, str]:
    """整片标全或整片不标。返回 (是否合法, 人话)。"""
    total = len(roles)
    done = sum(1 for r in roles if r)
    if done == 0:
        return True, f"节奏未标注（0/{total}），允许"
    if done == total:
        return True, f"节奏已标全（{done}/{total}）"
    return False, f"节奏只标了 {done}/{total} 镜 —— 要么整片都标，要么一镜都不标"


def rhythm_hints(shots: list[dict], *,
                 hook_window_seconds: float = 5.0,
                 flat_run: int = 6) -> list[str]:
    """三条**只提示不拦**的节奏检查（导演判断不是对错）。

    shots: [{"idx":int, "start_sec":float, "rhythm":str|None}, ...] 按时间排序。
    """
    hints: list[str] = []
    tagged = [s for s in shots if s.get("rhythm")]
    if not tagged or len(tagged) != len(shots):
        return ["节奏未标全，跳过节奏曲线检查"]

    opening = [s for s in shots if float(s["start_sec"]) < hook_window_seconds]
    if opening and not any(s.get("rhythm") == "hook" for s in opening):
        hints.append(f"开篇 {hook_window_seconds:g} 秒内没有任何 hook —— 短视频的去留就在这几秒")

    for i, s in enumerate(shots):
        if s.get("rhythm") != "payoff":
            continue
        before = {x.get("rhythm") for x in shots[:i]}
        if not (before & {"setup", "build"}):
            hints.append(f"镜 {s.get('idx')} 标了 payoff，但前面没有 setup/build —— 兑现的是什么？")

    run_role, run_start, run_len = None, 0, 0
    for i, s in enumerate(shots):
        role = s.get("rhythm")
        if role == run_role:
            run_len += 1
        else:
            if run_role and run_len >= flat_run:
                hints.append(f"镜 {run_start}–{i - 1} 连着 {run_len} 镜都是 {run_role} —— 节奏在这里是平的")
            run_role, run_start, run_len = role, i, 1
    if run_role and run_len >= flat_run:
        hints.append(f"镜 {run_start}–{len(shots) - 1} 连着 {run_len} 镜都是 {run_role} —— 节奏在这里是平的")
    return hints


__all__ = [
    "GateResult", "check_camera", "validate_tags", "check_category_evidence",
    "check_vague", "check_rhythm_coverage", "rhythm_hints",
    "ACTION_PASS", "ACTION_DOWNGRADE", "ACTION_WARN", "ACTION_SKIP",
]
