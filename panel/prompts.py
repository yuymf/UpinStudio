"""prompts.py — 逐镜头双通道提示词生成引擎（JoyCaption 画面反推 + ShareGPT4Video 时序动力学）

面向生成式 AI 基础设施的单一真源规范：
1. prompt_image（单分镜画面反推）：
   针对单帧 keyframe，遵循 JoyCaption 摄影稠密范式：
   空间构图 + 光学焦段景深 + 胶片影调 + 微观材质细节（面向 FLUX.1 / Midjourney / SDXL）。
2. prompt_video（剪辑点时序动力学）：
   针对两剪辑点之间（start_sec -> end_sec）的时序演变，遵循 ShareGPT4Video 四段式动力学结构：
   [Camera Motion] + [Scene Dynamics] + [Subject Action] + [Lighting & Tone]（面向 Kling / Runway / Sora）。
"""
from __future__ import annotations

from typing import Any

# 景别 -> 镜头与焦段推断映射（JoyCaption 光学摄影范式）
_SCALE_OPTICS: dict[str, dict[str, str]] = {
    "extreme_close_up": {
        "lens": "100mm macro lens, f/2.8",
        "dof": "extremely shallow depth of field with razor-sharp focal plane and exquisite macro details",
        "composition": "extreme close-up macro framing capturing micro textures and pore-level subtleties",
    },
    "close_up": {
        "lens": "85mm portrait prime lens, f/1.4",
        "dof": "creamy shallow depth of field, natural circular optical bokeh blurring background elements",
        "composition": "intimate close-up portrait framing focusing on facial expression and nuanced subject details",
    },
    "medium_close_up": {
        "lens": "50mm prime lens, f/2.0",
        "dof": "gentle background separation with smooth focal falloff",
        "composition": "medium close-up bust shot, balanced head-and-shoulders composition",
    },
    "medium_shot": {
        "lens": "35mm cinematic lens, f/2.8",
        "dof": "moderate depth of field preserving contextual surroundings with cinematic clarity",
        "composition": "classic medium waist shot framing subject interaction with the environment",
    },
    "medium_long_shot": {
        "lens": "35mm prime lens, f/4.0",
        "dof": "deep depth of field maintaining sharp foreground to midground transition",
        "composition": "cowboy framing showing knees-up posture and immediate spatial context",
    },
    "long_shot": {
        "lens": "24mm wide-angle lens, f/5.6",
        "dof": "deep focus showing intricate environmental textures across spatial planes",
        "composition": "full-body environmental framing contextualizing subject scale in physical space",
    },
    "extreme_long_shot": {
        "lens": "16mm ultra-wide cine lens, f/8.0",
        "dof": "infinite depth of field with pristine panoramic sharpness edge-to-edge",
        "composition": "expansive panoramic landscape framing, vast atmospheric perspective",
    },
}

_DEFAULT_OPTICS = {
    "lens": "35mm anamorphic prime lens, f/2.8",
    "dof": "cinematic depth of field with delicate bokeh falloff",
    "composition": "cinematic golden-ratio framing with balanced visual hierarchy",
}

# 运镜 -> ShareGPT4Video 严格运镜动能映射
_CAMERA_MOTION_TEMPLATES: dict[str, str] = {
    "static": "Static locked-off camera on tripod, stable observation frame with zero camera drift",
    "pan_left": "Smooth continuous camera pan from right to left, sweeping horizontally across the scene",
    "pan_right": "Fluid lateral camera pan tracking from left to right, revealing environmental context",
    "tilt_up": "Vertical camera tilt upwards, ascending perspective from ground level towards the sky/ceiling",
    "tilt_down": "Gradual downward camera tilt, descending visual angle focusing on foreground elements",
    "zoom_in": "Controlled optical zoom-in punch moving closer to the focal subject, intensifying visual emphasis",
    "zoom_out": "Slow steady optical zoom-out pullback, expanding perspective to reveal wider surroundings",
    "dolly_in": "Physical dolly forward track pushing smoothly through three-dimensional space towards subject",
    "dolly_out": "Measured dolly reverse tracking backwards through physical depth, isolating focal point",
    "truck_left": "Lateral tracking shot sliding parallel to the left alongside moving subject",
    "truck_right": "Dynamic tracking shot sliding horizontally to the right following subject movement",
    "crane_pedestal": "High-angle jib/crane vertical pedestal movement traversing cinematic elevation",
    "handheld": "Natural organic handheld camera with realistic micro-shakes and human operator momentum",
    "arc_orbit": "360-degree orbital arc shot circulating smoothly around the focal subject",
}


def build_shot_prompt_image(
    *,
    shot_scale: str | None = None,
    color_tone: str | None = None,
    mood: str | None = None,
    subject: str | None = None,
    frame_desc: str | None = None,
    description: str | None = None,
    subject_class: str | None = None,
    onscreen_text: str | None = None,
    lut_look: str | None = None,
) -> str:
    """生成单分镜画面反推提示词（JoyCaption 摄影稠密范式）。

    面向 FLUX.1 / Midjourney v6+ / SDXL。
    """
    scale_key = (shot_scale or "").strip().lower()
    optics = _SCALE_OPTICS.get(scale_key, _DEFAULT_OPTICS)

    core_desc = (description or frame_desc or "").strip()
    if not core_desc and subject:
        core_desc = f"a scene featuring {subject}"
    if not core_desc:
        core_desc = "a cinematic moment"

    subj_text = f", featuring {subject.strip()}" if subject and subject.strip() and subject.strip() not in core_desc else ""
    mood_text = f", {mood.strip()} atmosphere" if mood and mood.strip() else ", evocative cinematic ambiance"
    color_text = f", {color_tone.strip()} color grading" if color_tone and color_tone.strip() else ", rich cinematic color tones"
    class_text = f" in a {subject_class.strip()} style" if subject_class and subject_class.strip() else ""
    look_text = f", {lut_look.strip()}" if lut_look and lut_look.strip() else ", Kodak Vision3 500T 5219 filmic look"

    prompt = (
        f"A cinematic masterpiece photograph of {core_desc}{subj_text}{class_text}. "
        f"{optics['composition']}, shot on {optics['lens']}, {optics['dof']}. "
        f"Volumetric atmosphere, natural authentic lighting{mood_text}{color_text}{look_text}, "
        "hyper-detailed tactile textures, subtle film grain, pristine optics, 8k UHD resolution, highly detailed."
    )
    return prompt.strip()


def build_shot_prompt_video(
    *,
    start_sec: float = 0.0,
    end_sec: float = 0.0,
    camera: str | None = None,
    motion_band: str | None = None,
    action: str | None = None,
    subject: str | None = None,
    color_tone: str | None = None,
    mood: str | None = None,
    frame_desc: str | None = None,
    description: str | None = None,
    shot_scale: str | None = None,
) -> str:
    """生成剪辑点时序动力学提示词（ShareGPT4Video 四段式动力学结构）。

    [Camera Motion] + [Scene Dynamics] + [Subject Action] + [Lighting & Tone]
    面向 Kling (可灵) / Runway Gen-3 / Sora。
    """
    cam_key = (camera or "static").strip().lower()
    cam_motion = _CAMERA_MOTION_TEMPLATES.get(cam_key, f"Fluid camera motion with {cam_key} characteristics")

    # 运动强度补充
    band_key = (motion_band or "").strip().lower()
    if band_key == "strong":
        cam_motion += ", high kinematic velocity and rapid kinetic trajectory"
    elif band_key == "medium":
        cam_motion += ", steady controlled cinematic movement velocity"
    elif band_key == "weak":
        cam_motion += ", gentle subtle kinetic drift"

    # [Scene Dynamics]
    dur = max(0.1, end_sec - start_sec)
    scene_env = (description or frame_desc or "environmental scene").strip()
    scene_dynamics = (
        f"Continuous temporal progression over {dur:.2f} seconds within {scene_env}. "
        "Realistic fluid physical interactions, airborne ambient dust and environmental micro-currents, "
        "physically accurate momentum and natural inertia across the entire frame."
    )

    # [Subject Action]
    subj_name = (subject or "the central subject").strip()
    act_str = (action or "subtle natural movement").strip()
    if act_str == "none":
        subj_action = f"{subj_name} maintains steady poise with organic breathing micro-movements and spatial permanence."
    else:
        subj_action = f"{subj_name} actively executes realistic {act_str}, maintaining anatomically correct deformability and consistent mass conservation without morphing."

    # [Lighting & Tone]
    color_str = (color_tone or "natural film grade").strip()
    mood_str = (mood or "cinematic").strip()
    scale_str = (shot_scale or "cinematic").strip()
    lighting_tone = (
        f"Temporal light coherence under {color_str} lighting palette with {mood_str} tones. "
        f"Consistent {scale_str} optical illumination with natural photometric highlights moving across surfaces, "
        "seamless 60fps high frame rate temporal consistency."
    )

    prompt = (
        f"[Camera Motion]: {cam_motion}.\n"
        f"[Scene Dynamics]: {scene_dynamics}\n"
        f"[Subject Action]: {subj_action}\n"
        f"[Lighting & Tone]: {lighting_tone}"
    )
    return prompt.strip()


def build_dual_prompts(shot: dict[str, Any], asset_meta: dict[str, Any] | None = None) -> tuple[str, str]:
    """快捷工具：从一个 shot 字典（包含 tags / 字段）生成 (prompt_image, prompt_video)"""
    tags = shot.get("tags") or {}
    if not isinstance(tags, dict):
        tags = {}

    shot_scale = shot.get("shot_scale") or tags.get("shot_scale")
    camera = shot.get("camera") or tags.get("camera")
    motion_band = shot.get("motion_band") or tags.get("motion_band")
    color_tone = shot.get("color_tone") or tags.get("color_tone")
    mood = shot.get("mood") or tags.get("mood")
    subject = shot.get("subject") or tags.get("subject")
    frame_desc = shot.get("frame_desc") or tags.get("frame")
    description = shot.get("description") or tags.get("description")
    onscreen_text = shot.get("onscreen_text") or tags.get("onscreen_text")
    action = shot.get("action") or tags.get("action")

    meta = asset_meta or {}
    subject_class = shot.get("subject_class") or tags.get("subject_class") or meta.get("subject_class")

    start_sec = float(shot.get("start_sec") or 0.0)
    end_sec = float(shot.get("end_sec") or 0.0)

    p_img = build_shot_prompt_image(
        shot_scale=shot_scale,
        color_tone=color_tone,
        mood=mood,
        subject=subject,
        frame_desc=frame_desc,
        description=description,
        subject_class=subject_class,
        onscreen_text=onscreen_text,
    )

    p_vid = build_shot_prompt_video(
        start_sec=start_sec,
        end_sec=end_sec,
        camera=camera,
        motion_band=motion_band,
        action=action,
        subject=subject,
        color_tone=color_tone,
        mood=mood,
        frame_desc=frame_desc,
        description=description,
        shot_scale=shot_scale,
    )

    return p_img, p_vid
