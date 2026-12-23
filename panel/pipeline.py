"""pipeline.py — 视频资产多阶段处理进度与状态编排（Pipeline Status）

给前端与外部 agent 暴露整片（asset）的可观测流水线状态：
- scene_cut: 切镜状态（done / pending）
- subtitles: SRT 字幕生成状态（done / no_speech / 过程态）
- bgm: 音乐识别状态（done / pending / none）
- tagging_progress: AI 语义打标进度（tagged / total / pct / text）
"""
from __future__ import annotations

from typing import Any
from . import db

#: 字幕阶段的**终态**集合：这两个值都表示「这条素材的字幕阶段到此结束，不会再动」。
#: - `done`      —— 有真实对白，SRT 已落库；
#: - `no_speech` —— 已判定本片无人声对白，永远不会写 SRT（见 `panel/asr.py` L0/L4）。
#:
#: 所有「进度 / 待办 / 待认领」口径都**必须**从这里取，禁止再出现 `= 'done'` 这种
#: 半穿透写法（卡 t_239c861d：backfill 会无限重认 no_speech 资产、HUD 卡死 99.7%
#: 并一直指着一条永远不会动的片子）。判「是否还有活」= 不在本集合内。
SUBTITLE_TERMINAL_STATES: tuple[str, ...] = ("done", "no_speech")

#: 有真实对白的终态（HUD 文案要把它和「无人声对白」分开数）
SUBTITLE_DONE = "done"
#: 已判定无人声对白的终态
SUBTITLE_NO_SPEECH = "no_speech"


def get_pipeline_status(asset_id: int) -> dict[str, Any] | None:
    """聚合计算指定资产的完整流水线状态（只读、单次查询、无副作用）。"""
    return db.get_asset_pipeline_status(asset_id)


def update_pipeline_status(asset_id: int, patch: dict[str, Any]) -> dict[str, Any] | None:
    """增量更新流水线状态快照缓存（写入即 commit）。"""
    return db.update_asset_pipeline_status(asset_id, patch)
