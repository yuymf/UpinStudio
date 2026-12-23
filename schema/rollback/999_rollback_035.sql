-- ============================================================================
-- 999_rollback_035.sql — 回滚 035_gen_closed_loop.sql（卡 t_2096011b）
--
-- 两张表都是**新增**表，`assets` / `shots` / `cinematic_techniques` 在 035 里
-- 一个字都没动，所以回滚只有 DROP，不涉及数据回填或列还原。
--
-- 磁盘侧不在本文件范围内：产物文件在 `DATA_ROOT/gen/<job_id>/`，删表不会删文件。
-- 要连产物一起清，先停面板写入，再人工核对 `gen/` 目录（本仓的规则是「删数据必须
-- 看得见删了什么」，不在回滚脚本里静默 rm -rf）。
--
-- 用法：psql "<库>" -f schema/rollback/999_rollback_035.sql
-- ============================================================================
BEGIN;

DROP TABLE IF EXISTS prompt_fidelity;
DROP TABLE IF EXISTS gen_jobs;

COMMIT;
