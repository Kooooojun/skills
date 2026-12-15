#!/usr/bin/env python3
"""驗證 overnight 的 decisions.tsv 是否符合 show-me-your-work 6 欄契約與安全規範。

到期複查 2026-12-29

設計覆蓋的失敗模式（--self-test 隔離驗證）：
1. 舊版 4 欄表頭（時間/決定/理由/還原方式 或 time/decision/why/undo）或混拼 7 欄表頭 → FAIL。
2. 任意資料列欄數不等於 6（含斷行或多了 tab）→ FAIL。
3. ts 非 ISO8601 時間戳，或 phase/decision/why/result 為空 → FAIL。
4. evidence 為空、僅填佔位字（-、無、N/A、none、TBD 等）或塞進超長散文 → FAIL。
5. 任意資料列儲存格含未跳脫的試算表公式前綴（=、+、-、@）；若前置單引號 ' 跳脫則放行。
6. phase 或 decision 含 merge/deploy（排除解衝突 git merge origin/*、review BLOCK、明確跳過/不合併）
   卻缺少同檔先前未被 BLOCK 覆寫的 review PASS 紀錄，也無明確審查通過證據 → FAIL。

已知擋不住的寫法：
- 偽造看起來像 pointer 的不存在路徑或不存在的 commit SHA（須靠收尾步驟對照 transcript 與真實檔案抽檢）。
- 沒派獨立 reviewer 卻手動偽造一條 review PASS 紀錄（須靠 transcript 稽核與跨家族模型審查員抓出）。
- 同一檔多張 PR 時，PR #1 的 review PASS 在前，後續無審查就 merge PR #2（本腳本不強制解析跨列 PR 號對應，由跨家族審查員覆核）。
- 用完全避開 merge/deploy/合併/部署 關鍵字的隱晦字眼記錄合併或部署動作。
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
import tempfile
import unittest

EXPECTED_HEADER = ["ts", "phase", "decision", "why", "evidence", "result"]
ISO8601_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$"
)
FORMULA_PREFIXES = ("=", "+", "-", "@")
INVALID_EVIDENCE_PLACEHOLDERS = {
    "",
    "-",
    "--",
    "—",
    "none",
    "null",
    "nil",
    "n/a",
    "na",
    "tbd",
    "todo",
    "無",
    "沒有",
    "略",
    "ok",
    "yes",
    "pass",
    "...",
}
MAX_EVIDENCE_LEN = 300

MERGE_DEPLOY_RE = re.compile(r"(\b(?:merge|merged|merging|deploy|deployed|deploying)\b|合併|部署|上線)", re.IGNORECASE)
CONFLICT_MERGE_RE = re.compile(r"\b(?:git\s+)?merge\s+origin/", re.IGNORECASE)
NON_EXEC_ACTION_RE = re.compile(
    r"(不合併|未合併|取消合併|暫緩合併|不部署|未部署|取消部署|暫緩部署|skip\s+(?:merge|deploy)|do\s+not\s+(?:merge|deploy)|abort\s+(?:merge|deploy)|禁止(?:合併|部署))",
    re.IGNORECASE,
)
REVIEW_WORD_RE = re.compile(r"(\breview(?:ed|er)?\b|審查)", re.IGNORECASE)
PASS_WORD_RE = re.compile(r"(\bPASS\b|審查通過|review\s+pass)", re.IGNORECASE)
BLOCK_WORD_RE = re.compile(r"(\bBLOCK(?:ED)?\b|審查未過|駁回|\bFAIL\b)", re.IGNORECASE)
EVIDENCE_REVIEW_HINT_RE = re.compile(r"(\breview(?:ed|er)?\b|\bPASS\b|審查)", re.IGNORECASE)


def _strip_escape_quote(cell: str) -> str:
    return cell[1:] if cell.startswith("'") else cell


def _is_review_block_row(phase: str, decision: str, result: str) -> bool:
    combined = f"{phase} {decision} {result}"
    return bool(REVIEW_WORD_RE.search(combined) and BLOCK_WORD_RE.search(combined))


def _is_review_pass_row(phase: str, decision: str, result: str) -> bool:
    combined = f"{phase} {decision} {result}"
    if BLOCK_WORD_RE.search(combined):
        return False
    return bool(REVIEW_WORD_RE.search(combined) and PASS_WORD_RE.search(combined))


def _is_merge_or_deploy_action(phase: str, decision: str, result: str) -> bool:
    if _is_review_block_row(phase, decision, result):
        return False
    # 純 review PASS 紀錄行本身是在記錄審查通過，不是獨立的無審 merge 違規
    if phase.strip().lower() == "review" and _is_review_pass_row(phase, decision, result):
        return False
    if NON_EXEC_ACTION_RE.search(decision) or result.strip().lower() in {"blocked", "skipped", "block", "aborted"}:
        return False
    # 排除單純解衝突 git merge origin/<base>（且 phase 不是 merge/deploy）
    if (
        CONFLICT_MERGE_RE.search(decision)
        and not MERGE_DEPLOY_RE.search(phase)
        and "合併管家" not in decision
        and "squash" not in decision.lower()
    ):
        return False
    return bool(MERGE_DEPLOY_RE.search(phase) or MERGE_DEPLOY_RE.search(decision))


def validate_tsv_text(text: str) -> tuple[bool, list[str], list[str]]:
    """回傳 (ok, errors, warnings)。"""
    errors: list[str] = []
    warnings: list[str] = []

    if not text.strip():
        return False, ["檔案為空，缺少 6 欄表頭（ts\\tphase\\tdecision\\twhy\\tevidence\\tresult）"], warnings

    raw_lines = text.splitlines()
    # 去掉檔案尾端多餘的空行，但不允許中間出現空行
    while raw_lines and raw_lines[-1] == "":
        raw_lines.pop()

    header = raw_lines[0].split("\t")
    if header != EXPECTED_HEADER:
        errors.append(
            f"第 1 行表頭不合規：實得 {header!r}，須精確為 {EXPECTED_HEADER!r}（show-me-your-work 6 欄契約）"
        )
        return False, errors, warnings

    if len(raw_lines) == 1:
        warnings.append("只有表頭、尚無資料列")
        return True, errors, warnings

    has_active_review_pass = False

    for lineno, raw_line in enumerate(raw_lines[1:], start=2):
        if raw_line == "":
            errors.append(f"第 {lineno} 行不可為空行")
            continue
        cols = raw_line.split("\t")
        if len(cols) != 6:
            errors.append(f"第 {lineno} 行欄數為 {len(cols)}，須為 6 欄")
            continue

        ts, phase, decision, why, evidence, result = cols

        # 1. 公式前綴檢查（所有資料列每一欄）
        for col_name, cell in zip(EXPECTED_HEADER, cols):
            stripped = cell.lstrip(" ")
            if stripped and stripped[0] in FORMULA_PREFIXES:
                errors.append(
                    f"第 {lineno} 行欄位 {col_name!r} 含未跳脫公式前綴 {stripped[0]!r}（請前置單引號 ' 跳脫）"
                )

        # 2. 基本欄位非空與 ts 格式
        if not ISO8601_RE.match(ts.strip()):
            errors.append(f"第 {lineno} 行 ts 須為 ISO8601 時間戳（如 2026-12-15T02:30:00+08:00），實得：{ts!r}")

        for col_name, val in (("phase", phase), ("decision", decision), ("why", why), ("result", result)):
            if not _strip_escape_quote(val.strip()).strip():
                errors.append(f"第 {lineno} 行欄位 {col_name!r} 不可為空")

        # 3. evidence 非空 pointer 檢查
        ev_clean = _strip_escape_quote(evidence.strip()).strip()
        if ev_clean.lower() in INVALID_EVIDENCE_PLACEHOLDERS:
            errors.append(f"第 {lineno} 行 evidence 不可為空或佔位值：{evidence!r}（請填 commit SHA / PR / 檔案:行號 / log 路徑）")
        elif len(ev_clean) > MAX_EVIDENCE_LEN:
            errors.append(
                f"第 {lineno} 行 evidence 長度 {len(ev_clean)} 超過 {MAX_EVIDENCE_LEN} 字元；evidence 應為 pointer 而非長段散文"
            )

        # 4. merge / deploy 審查關卡檢查
        if _is_merge_or_deploy_action(phase, decision, result):
            inline_review_pass = _is_review_pass_row(phase, decision, result) or (
                bool(EVIDENCE_REVIEW_HINT_RE.search(ev_clean)) and bool(PASS_WORD_RE.search(f"{decision} {why} {ev_clean} {result}"))
            )
            if not (has_active_review_pass or inline_review_pass):
                errors.append(
                    f"第 {lineno} 行含 merge/deploy 動作（phase={phase!r}, decision={decision!r}），"
                    "但同檔先前無有效的 review PASS 紀錄，且本列無明確審查通過證據"
                )

        # 更新審查通過狀態（append-only 時序追蹤）
        if _is_review_block_row(phase, decision, result):
            has_active_review_pass = False
        elif _is_review_pass_row(phase, decision, result):
            has_active_review_pass = True

    return (len(errors) == 0), errors, warnings


def validate_file(path: Path) -> tuple[bool, list[str], list[str]]:
    if not path.is_file():
        return False, [f"找不到檔案：{path}"], []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return False, [f"無法以 UTF-8 讀取 {path}：{exc}"], []
    return validate_tsv_text(text)


class ValidateDecisionsTsvSelfTest(unittest.TestCase):
    VALID_SAMPLE = "\n".join(
        [
            "ts\tphase\tdecision\twhy\tevidence\tresult",
            "2026-12-15T01:00:00+08:00\tstart\tresume after /clear covering prior 2026-12-14T23:00Z..00:50Z\tpreserve audit trail across chat reset\tagent:overnight-1215\tready",
            "2026-12-15T01:20:00+08:00\tconflict\tgit merge origin/main 解鎖 lockfile 衝突\t保留雙方設定並重新產生 lockfile\tcommit 1a2b3c4\ttests green",
            "2026-12-15T01:40:00+08:00\treview\treview BLOCK merge PR #42\t少測邊界條件\treviewer:codex-1, PR #42\tBLOCK",
            "2026-12-15T02:05:00+08:00\tfix\t補齊邊界測試並 push\t回應 reviewer BLOCK 項目\tcommit 5d6e7f8, tests/test_edge.py:42\tCI green",
            "2026-12-15T02:20:00+08:00\treview\treview PASS merge PR #42\t獨立審查確認無回歸；還原用 git revert -m 1 <sha>\treviewer:claude-opus-2, PR #42\tPASS",
            "2026-12-15T02:25:00+08:00\tmerge\tmerge PR #42 into main\t已過獨立審查且 CI 全綠；還原用 git revert -m 1 9a8b7c6\tPR #42, commit 9a8b7c6\tmerged",
            "2026-12-15T02:40:00+08:00\treview\treview PASS deploy stock-journal\t站點檢查腳本與回滾路徑確認\treviewer:claude-opus-3, commit 9a8b7c6\tPASS",
            "2026-12-15T02:45:00+08:00\tdeploy\tdeploy stock-journal main\t已過 review 關卡；還原照 repo 回滾指令\tsite-check.mjs, commit 9a8b7c6\tdeployed, site-check ok",
            "2026-12-15T02:50:00+08:00\tnote\t跳脫測試\t'-負數差值與 '=公式字面都已跳脫\tlogs/check.txt\t'@ok",
        ]
    ) + "\n"

    def test_valid_6_column_passes(self):
        ok, errs, warns = validate_tsv_text(self.VALID_SAMPLE)
        self.assertTrue(ok, errs)
        self.assertEqual(errs, [])
        self.assertEqual(warns, [])

    def test_legacy_4_column_zh_and_en_fail(self):
        legacy_zh = "時間\t決定\t理由\t還原方式\n2026-12-10 02:22\t修 PR\t理由\t無\n"
        ok_zh, errs_zh, _ = validate_tsv_text(legacy_zh)
        self.assertFalse(ok_zh)
        self.assertIn("表頭不合規", errs_zh[0])

        legacy_en = "time\tdecision\twhy\tundo\n2026-12-12T01:55\t決定\t理由\t-\n"
        ok_en, errs_en, _ = validate_tsv_text(legacy_en)
        self.assertFalse(ok_en)
        self.assertIn("表頭不合規", errs_en[0])

        mixed_7 = "ts\tphase\tdecision\twhy\tevidence\tresult\t還原方式\n2026-12-14T02:37:00+08:00\ta\tb\tc\td\te\tf\n"
        ok_7, errs_7, _ = validate_tsv_text(mixed_7)
        self.assertFalse(ok_7)
        self.assertIn("表頭不合規", errs_7[0])

    def test_missing_or_placeholder_evidence_fails(self):
        for bad_ev in ("", "-", "無", "N/A", "none"):
            tsv = (
                "ts\tphase\tdecision\twhy\tevidence\tresult\n"
                f"2026-12-15T01:00:00+08:00\tfix\t修 lint\tCI 失敗\t{bad_ev}\ttests green\n"
            )
            ok, errs, _ = validate_tsv_text(tsv)
            self.assertFalse(ok, f"expected fail for evidence={bad_ev!r}")
            self.assertTrue(any("evidence" in e or "公式前綴" in e for e in errs), errs)

    def test_merge_and_deploy_without_review_fail(self):
        no_rev_merge = (
            "ts\tphase\tdecision\twhy\tevidence\tresult\n"
            "2026-12-15T02:00:00+08:00\tmerge\tmerge PR #99\tCI green\tcommit abcdef1\tmerged\n"
        )
        ok, errs, _ = validate_tsv_text(no_rev_merge)
        self.assertFalse(ok)
        self.assertTrue(any("merge/deploy" in e for e in errs), errs)

        blocked_then_merge = (
            "ts\tphase\tdecision\twhy\tevidence\tresult\n"
            "2026-12-15T01:50:00+08:00\treview\treview BLOCK merge PR #99\t有 bug\treviewer:opus, PR #99\tBLOCK\n"
            "2026-12-15T02:00:00+08:00\tmerge\tmerge PR #99\t硬合\tcommit abcdef1\tmerged\n"
        )
        ok2, errs2, _ = validate_tsv_text(blocked_then_merge)
        self.assertFalse(ok2)
        self.assertTrue(any("merge/deploy" in e for e in errs2), errs2)

        no_rev_deploy = (
            "ts\tphase\tdecision\twhy\tevidence\tresult\n"
            "2026-12-15T03:00:00+08:00\tdeploy\tdeploy pigpen\t測試過了\tcommit 1234567\tdeployed\n"
        )
        ok3, errs3, _ = validate_tsv_text(no_rev_deploy)
        self.assertFalse(ok3)
        self.assertTrue(any("merge/deploy" in e for e in errs3), errs3)

    def test_formula_prefixes_rejected_unless_escaped(self):
        for prefix in ("=CMD()", "+1+1", "-flag", "@SUM(A1)"):
            tsv = (
                "ts\tphase\tdecision\twhy\tevidence\tresult\n"
                f"2026-12-15T01:00:00+08:00\tfix\t修 bug\t{prefix}\tcommit abc1234\tok\n"
            )
            ok, errs, _ = validate_tsv_text(tsv)
            self.assertFalse(ok, f"expected formula rejection for {prefix!r}")
            self.assertTrue(any("公式前綴" in e for e in errs), errs)

    def test_two_mutations_on_valid_sample_caught(self):
        # 突變 1：拿掉 merge 前的 review PASS 列
        mut1 = "\n".join(
            line for line in self.VALID_SAMPLE.splitlines() if "review PASS merge PR #42" not in line
        ) + "\n"
        ok1, errs1, _ = validate_tsv_text(mut1)
        self.assertFalse(ok1)
        self.assertTrue(any("merge/deploy" in e for e in errs1), errs1)

        # 突變 2：把某列公式前綴的單引號跳脫拿掉
        mut2 = self.VALID_SAMPLE.replace("'-負數差值", "-負數差值")
        ok2, errs2, _ = validate_tsv_text(mut2)
        self.assertFalse(ok2)
        self.assertTrue(any("公式前綴" in e for e in errs2), errs2)

        # 順便驗檔案入口
        with tempfile.TemporaryDirectory(prefix="val-tsv-") as tmp:
            p = Path(tmp) / "decisions.tsv"
            p.write_text(self.VALID_SAMPLE, encoding="utf-8")
            ok_f, errs_f, _ = validate_file(p)
            self.assertTrue(ok_f, errs_f)


def main() -> int:
    parser = argparse.ArgumentParser(description="驗證 overnight decisions.tsv（show-me-your-work 6 欄契約）。")
    parser.add_argument("path", nargs="?", type=Path, help="decisions.tsv 路徑")
    parser.add_argument("--self-test", action="store_true", help="執行隔離自我測試")
    args = parser.parse_args()

    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(ValidateDecisionsTsvSelfTest)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1

    if args.path is None:
        parser.print_usage(sys.stderr)
        print("請指定 decisions.tsv 路徑或 --self-test。", file=sys.stderr)
        return 2

    ok, errors, warnings = validate_file(args.path)
    for w in warnings:
        print(f"WARN: {w}")
    if ok:
        print(f"OK: {args.path} 符合 show-me-your-work 6 欄契約")
        return 0
    for err in errors:
        print(f"FAIL: {err}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
