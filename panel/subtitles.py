"""subtitles.py — Whisper 真实语音对白转写与 SRT 管理

铁律契约：
1. 严禁将视觉画面描述（description）或生图提示词塞进字幕轨冒充台词！
2. 只有真实执行 Whisper ASR 生成的时码对白，才落入 assets.transcript_srt；
3. 未转写完成前，状态显式透出 pending，不提供伪造内容；
4. 转写实现统一走 `panel.asr`（进程内 faster-whisper，模型 large-v3-turbo 优先），
   与 `scripts/whisper_worker.py` 共用同一套模型解析与转写参数 —— 面板不再调
   openai-whisper CLI（它只吃模型名 / .pt 路径，吃不了本机的 CTranslate2 目录）。
"""
from __future__ import annotations

import logging
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

from . import asr, db

logger = logging.getLogger(__name__)


def parse_srt_content(srt_text: str) -> list[dict[str, Any]]:
    """解析标准 SRT 文本为结构化列表 [{idx, start, end, tc, text}]。"""
    if not srt_text or not srt_text.strip():
        return []

    entries: list[dict[str, Any]] = []
    # 按照连续双换行分割 block
    blocks = re.split(r"\n\s*\n", srt_text.strip())

    for b in blocks:
        lines = [line.strip() for line in b.splitlines() if line.strip()]
        if len(lines) < 2:
            continue

        # 第一行可能是数字编号，也可能直接是时间码
        tc_line = ""
        text_lines: list[str] = []
        if "-->" in lines[0]:
            tc_line = lines[0]
            text_lines = lines[1:]
        elif len(lines) >= 2 and "-->" in lines[1]:
            tc_line = lines[1]
            text_lines = lines[2:]
        else:
            continue

        tc_parts = tc_line.split("-->")
        if len(tc_parts) != 2:
            continue

        start_str = tc_parts[0].strip()
        end_str = tc_parts[1].strip()

        def _parse_tc_to_sec(s: str) -> float:
            try:
                # 00:01:23,456 or 00:01:23.456
                s_clean = s.replace(",", ".")
                parts = s_clean.split(":")
                if len(parts) == 3:
                    return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
                if len(parts) == 2:
                    return float(parts[0]) * 60 + float(parts[1])
                return float(parts[0])
            except Exception:
                return 0.0

        start_sec = _parse_tc_to_sec(start_str)
        end_sec = _parse_tc_to_sec(end_str)
        text = " ".join(text_lines).strip()

        entries.append({
            "idx": len(entries),
            "start": round(start_sec, 3),
            "end": round(end_sec, 3),
            "tc": f"{start_str} --> {end_str}",
            "text": text,
            "semantic": bool(text),
        })

    return entries


def count_srt_cues(srt_text: str | None) -> int:
    """SRT 文本 → 真实字幕句数（一个 SRT 块 = 一句）。

    口径与 `asr.format_srt` **严格对称**：那边每写一个块就带一条 `-->` 时码行，
    这边就数能解析出时码的块；空文本块在 `format_srt` 里根本不写、在这里也不计。
    也正因复用同一个 `parse_srt_content`，徽章上的句数 == 工作台字幕列表里渲染的行数，
    不会出现「徽章说 N 句、下面列 M 行」的第二处假话。

    绝不接受「镜头语义描述数」冒充它 —— 那是另一条流水线（`shots.tags->>'description'`）。
    """
    return len(parse_srt_content(srt_text or ""))


def run_whisper_transcribe(
    video_path: str | Path,
    *,
    model: str | Path | None = None,
    language: str = "zh",
    output_dir: str | Path | None = None,
) -> str | None:
    """进程内 faster-whisper 转写，返回 SRT 文本。

    `model=None` 时走 `panel.asr.resolve_whisper_model()`（large-v3-turbo 优先），
    与 `scripts/whisper_worker.py` 完全同一套模型与参数。
    """
    vp = Path(video_path)
    if not vp.is_file():
        logger.error("Video file does not exist: %s", video_path)
        return None

    try:
        result = asr.transcribe_file(
            vp,
            model_path=model,
            options={"language": language} if language else None,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Whisper transcribe error: %s", exc)
        return None

    if not result.srt.strip():
        logger.error(
            "Whisper finished but produced no cues for %s（%s，丢弃 %d 段）",
            vp, result.no_speech_reason or "no_segments", len(result.dropped),
        )
        return None


    out_d = Path(output_dir) if output_dir else Path(tempfile.mkdtemp(prefix="whisper_"))
    out_d.mkdir(parents=True, exist_ok=True)
    (out_d / f"{vp.stem}.srt").write_text(result.srt, encoding="utf-8")
    return result.srt


def transcribe_asset_async(asset_id: int, model: str | Path | None = None) -> None:
    """后台异步执行 Whisper 转写并回填数据库。"""
    def _worker():
        try:
            raw_path = db.get_asset_raw_path(asset_id)
            if not raw_path or not Path(raw_path).is_file():
                logger.warning("Asset %d raw video missing for transcribe", asset_id)
                db.update_asset_pipeline_status(asset_id, {"subtitles": "none", "subtitles_error": "file_missing"})
                return

            db.update_asset_pipeline_status(asset_id, {"subtitles": "transcribing"})
            result = asr.transcribe_file(Path(raw_path), model_path=model)
            if result.cues:
                with db.write_connect() as conn, conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE assets
                           SET transcript_text = %(text)s,
                               transcript_srt = %(srt)s,
                               pipeline_status = jsonb_set(
                                   coalesce(pipeline_status, '{}'::jsonb),
                                   '{subtitles}',
                                   '"done"'::jsonb,
                                   true
                               )
                         WHERE id = %(id)s
                        """,
                        {"text": result.text, "srt": result.srt, "id": asset_id},
                    )
                    conn.commit()
                logger.info(
                    "Asset %d Whisper transcribe finished and saved (model=%s, cues=%d)",
                    asset_id, result.model_label, len(result.cues),
                )
            else:
                reason = result.no_speech_reason or "no_speech"
                logger.info("Asset %d 判定无对白（%s），不落字幕", asset_id, reason)
                db.update_asset_pipeline_status(
                    asset_id,
                    {
                        "subtitles": asr.SUBTITLES_NO_SPEECH,
                        "subtitles_no_speech_reason": reason,
                        "subtitles_dropped_segments": len(result.dropped),
                    },
                )

        except Exception as exc:  # noqa: BLE001
            logger.exception("transcribe worker error on asset %d: %s", asset_id, exc)
            db.update_asset_pipeline_status(asset_id, {"subtitles": "error", "subtitles_error": str(exc)})

    t = threading.Thread(target=_worker, name=f"whisper-{asset_id}", daemon=True)
    t.start()
