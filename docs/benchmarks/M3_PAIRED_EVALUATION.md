# CodeKeel (龙骨) M3 Paired Historical-Commit Evaluation Report

Date: 2026-12-23  
Design Reference: [DESIGN_V2.md](../DESIGN_V2.md) (Principle 4, Section 5, Section 8.5, Section 9, Section 10)  
Base Verified M2 Commit: `46673e0` (`origin/main`)  
Harness: [scripts/eval_m3_paired.py](../../scripts/eval_m3_paired.py)  
Task Manifest: [m3_tasks_manifest.json](m3_tasks_manifest.json)  
Raw & Aggregated Data: [m3_paired_results.json](m3_paired_results.json)

---

## 1. Executive Summary & Section 9.2 Continuation Gate Verdict

> **Verdict: GATE NOT PASSED — HOLD M5 RULES STAGE.**  
> Per `DESIGN_V2.md` Principle 4 (*"先证明有用，再加功能。第 9 节的对比试验不通过，就不继续加规则"*) and Section 9.2 (*"未达到时先分析失败任务并改地图，不进入规则阶段"*), CodeKeel must NOT advance to the M5 rules stage yet and `main` remains at verified M2 (`46673e0`) until the map/index improvements identified in Section 6 are implemented and re-tested.

| Section 9.2 Gate Criterion | Required | Measured (24 tasks × 3 repeats = 216 runs) | Status |
| --- | --- | --- | --- |
| Median `localization_tokens` reduction (Arm 3 vs Arm 1) | `>= 30.0%` | **`-2.9%`** (`16,863.5` vs `16,386.7`, 95% CI `[-47.8%, +29.0%]`, Wilcoxon `p = 0.1515`; paired median diff `-1,531.3`, 17W / 7L) | **FAIL** |
| `file_hit_rate` not lower than Arm 1 | `Arm 3 >= Arm 1` | **`0.979`** vs `0.972` mean (`1.000` vs `1.000` median; 1W / 0L / 23T) | **PASS** |
| `task_success_rate` not lower than Arm 1 | `Arm 3 >= Arm 1` | **`0.847`** (`61/72`) vs `0.861` (`62/72`) mean (`1.000` vs `1.000` median; 1W / 2L / 21T, `p = 1.000`) | **FAIL** (-1 run) |
| Beats Arm 2 on `file_hit_rate` OR `localization_tokens` | `A3 > A2` hit OR `A3 < A2` loc | Beats Arm 2 on `localization_tokens`: **`16,863.5` vs `18,718.3`** (`-9.9%`, paired median diff `-2,860.5`, 18W / 6L, **`p = 0.0291`**); ties `file_hit_rate` (`0.979` vs `0.979`) | **PASS** |
| **Overall Gate** | All 4 pass | **2 / 4 passed** | **FAIL (HOLD)** |

### Key Finding: Strong Category Split
While the 24-task aggregate median fell short of the `-30%` threshold, stratifying by task category reveals a sharp, mechanistically clear split:
- **`改接口` (Interface / multi-caller changes, n = 8)**: Arm 3 achieved **`-35.2%` median localization tokens** (`21,634` vs `33,401`), **`-40.8%` median API prompt tokens** (`134,792` vs `227,668`), and **`0.0%` caller miss rate** (`0/24` runs vs `5.6%` in Arm 1) — winning 7 of 8 interface tasks (6/6 on `afsim-backend`).
- **`修缺陷` (Bugfixes, n = 8)**: Arm 3 achieved **`-29.3%` median localization tokens** (`7,645` vs `10,811`), **`-29.1%` median API prompt tokens** (`33,676` vs `47,466`), and **`100%` task success** (`24/24` vs `95.8%` in Arm 1) — winning 7 of 8 bugfix tasks.
- **`加功能` (Feature additions, n = 8)**: Arm 3 regressed **`+13.7%` median localization tokens** (`33,641` vs `29,574`) and **`+51.7%` median API prompt tokens**, pulling the overall 24-task median from negative down to `-2.9%`.

Arm 3 tool adoption was **`91.7%`** (`66/72` runs invoked `codekeel orient/zoom/trace`), confirming that adoption was no longer the bottleneck after pilot tuning; the bottleneck is **what the map indexes** (string-registered tools/presets/literals) and **redundant post-orient `rg`/`ls` behavior**.

---

## 2. Experimental Protocol & Controls (Section 9.1)

- **Repositories (2 real Python repos, cloned read-only into `/tmp/codekeel_m3_eval/repos/`)**:
  1. `afsim-backend` (`backend/` + `mcp/`, ~637 Python files): 19 tasks (`B01–B06, B08`, `F01–F04, F07–F08`, `I01–I03, I05–I06, I08`).
  2. `marglot` (`yangtaihong59/marglot`, ~60 Python files, Chinese docstrings): 5 tasks (`B07`, `F05–F06`, `I04, I07`).
- **Task Screening (`scripts/build_m3_manifest.py` + `scripts/eval_m3_paired.py screen`)**:
  - 24 real historical commits balanced across `修缺陷` (8), `加功能` (8), and `改接口` (8).
  - Every commit passed Fail-to-Pass (F2P) screening: held-out commit tests pass at commit `C` and fail at parent `C~1` with `C`'s tests overlaid.
  - Ground-truth file sets (`gt_files`) were derived by greedy 1-minimal reversion of non-test files.
  - Commits whose tests referenced new symbol names absent at `C~1` were excluded; prompts were rewritten from requirements without leaking target file names or new function names.
- **Leak-Free Starting State**:
  - Each base workspace was materialized from `C~1` as a fresh single-commit git repository (`base`) with zero future git history.
  - CodeKeel SQLite index (`index.db`, stored outside the workspace) and Arm 2 static manifest (`manifest.md`) were built strictly from `C~1`. Neither repo had a hand-authored `codekeel.yaml` (both ran in `auto_partitioned=True` mode).
- **Agent Harness & Controls**:
  - Agent CLI: `/home/user/.local/bin/pi -p --mode json --no-session --no-context-files --no-mcp --no-skills --no-extensions --no-prompt-templates --model deepseek/deepseek-flash --thinking low`.
  - Identical hard limits across all 3 arms: `MAX_TOOL_CALLS = 60`, `WALL_CLOCK_S = 900s`.
  - **Arm 1 (`grep_read`)**: Base prompt only (`bash`/`rg`/`find`/`read`/`edit`/`write`; `codekeel` absent from `PATH`).
  - **Arm 2 (`static_manifest`)**: Base prompt + task-agnostic directory tree & round-robin public signatures from `C~1` in `--append-system-prompt`, budget-calibrated from pilot Arm 3's per-repo upper bound (`8,192 B` for `afsim-backend`, `3,072 B` for `marglot` — fitting the complete directory tree + public signatures without directory truncation).
  - **Arm 3 (`codekeel`)**: Base prompt + `skills/codekeel/SKILL.md` (`429` tokens) in `--append-system-prompt` + `codekeel` CLI on `PATH` pointed at `C~1`'s `index.db`.
  - **Execution**: 3 interleaved repeats × 3 arms × 24 tasks = **216 paired runs** (shuffled with seed `20261223`, concurrency `6`). All 216 runs finished cleanly (`0` killed, `0` harness errors, wall time `23m57s`, total API cost `$5.1235`).
  - **Anti-Tampering Verification**: After capturing `final.diff`, all test files were reverted to `C~1`, agent-added tests removed, held-out commit test files overlaid from `C`, and `pytest` executed to verify all F2P and P2P tests pass.

---

## 3. Pilot Iteration Log (8 Pilot Tasks, `8 × 3 × 3 = 72` Baseline Runs + Diagnostics)

Before running the full 24-task experiment, we ran an 8-task pilot (`B01, B02, B07, F01, F02, I01, I02, I04`). The pilot uncovered four general CodeKeel defects (plus two harness scoring bugs):

| Pilot Stage | Arm 3 Adoption | Arm 3 File Hit | Arm 3 Median `loc_tok` (8 tasks) | Arm 3 Median API Prompt (8 tasks) | Key Finding / Change Applied |
| --- | ---: | ---: | ---: | ---: | --- |
| **Pilot v1 (M2 baseline `46673e0`)** | 54.2% (13/24) | 0.958 | `20,764` (`+28.7%` vs A1 `16,134`) | `88,486` (`+20.3%`) | 12/13 `codekeel orient` queries returned `未找到匹配目标`; `backend/src` collapsed into 1 subsystem (`backend.src`); `complete_migrated_draft` showed `调用方 0`. |
| **Pilot v2 (orient + cards + skill)** | 91.7% (22/24) | 1.000 | `16,225` (`+0.6%` vs A1) | `63,648` (`-13.5%`) | Added `file` nodes + `path`/`signature` to Tier 5, IDF-weighted Tier 5b partial fallback (`>= 2` concepts, `<= 8` candidates, never guesses), line ranges on candidates, import-only callback callers on L4, inline `相关测试`/`受影响文件` in `影响面`, monorepo `*/src/<pkg>` auto-partition, concise `SKILL.md` (`726` -> `429` tokens). Also fixed harness `first_edit` path-substring bug and `cd <abs_ws>` path tracking. |
| **Pilot v3 (+ monorepo `*/src` resolver)** | 95.8% (23/24) | 1.000 | `15,148` (`-6.1%` vs A1) | `49,334` (`-32.9%`) | Discovered `_build_module_map()` only checked top-level `src/`/`lib/`, dropping all cross-file `from afsim_mcp...` imports in `backend/src` & `mcp/src`! Fixing nested `*/src` roots restored 10,000+ cross-zone edges on `afsim-backend`, and summarizing `常见名` (`dict.get`) in L3 stopped blind-spot noise from crowding out callers/callees. |

All map improvements were general (zero benchmark-specific logic) and covered by 3 new unit tests (`pytest -q`: 40 passed, `ruff check src tests`: clean).

---

## 4. Full 24-Task × 3-Arm × 3-Repeat Aggregate Results

All per-task metrics are first averaged across the 3 repeats per task, then aggregated across all 24 paired tasks (8 paired tasks for `caller_miss_rate`). Confidence intervals are 95% paired bootstrap intervals (`10,000` resamples); `p`-values are two-sided Wilcoxon signed-rank tests.

### 4.1 Per-Arm Summary (24 Tasks, 72 Runs per Arm)

| Metric | Arm 1 (`grep_read`) | Arm 2 (`static_manifest`) | Arm 3 (`codekeel`) |
| --- | --- | --- | --- |
| **`localization_tokens`** median [95% CI] | **`16,386.7`** `[12,673, 37,464]` | `18,718.3` `[12,550, 42,451]` | `16,863.5` `[10,064, 33,566]` |
| `localization_tokens` mean | `29,633.5` | `30,331.1` | **`27,346.7`** |
| `localization_tool_output_tokens` median [95% CI] | **`16,386.7`** `[12,673, 37,464]` | `17,337.3` `[10,622, 41,598]` | `16,434.5` `[9,635, 33,137]` |
| `localization_api_prompt_tokens` median [95% CI] | **`77,359.3`** `[54,292, 211,626]` | `86,375.5` `[55,492, 332,616]` | `84,958.0` `[42,886, 219,882]` |
| `localization_api_prompt_tokens` mean | `238,324.5` | `251,872.9` | **`232,287.8`** |
| `localization_tool_calls` median [95% CI] | **`9.17`** `[7.33, 14.67]` | `9.50` `[7.00, 19.33]` | `11.50` `[8.33, 17.33]` |
| **`file_hit_rate`** mean (median) | `0.972` (`1.000`) | **`0.979`** (`1.000`) | **`0.979`** (`1.000`) |
| **`task_success_rate`** mean (median) | `0.861` (`1.000`, 62/72) | **`0.875`** (`1.000`, 63/72) | `0.847` (`1.000`, 61/72) |
| **`caller_miss_rate`** mean (n=8 interface tasks) | `0.056` | `0.014` | **`0.000`** |
| **`codekeel_adoption_rate`** (72 runs) | `0.0%` | `0.0%` | **`91.7%`** (`66/72`) |

### 4.2 Paired Differences & Uncertainty (`Arm 3 - Arm 1` and `Arm 3 - Arm 2`)

*(Note: For cost/error metrics like tokens, tool calls, and caller miss rate, negative diff and positive reduction mean Arm 3 is better; `W/L/T` in the raw JSON counts `diff > 0 / diff < 0 / diff == 0`, so for lower-is-better metrics `Arm 3 better` is the `diff < 0` count.)*

| Metric | Arm 3 vs Arm 1: Paired Median Diff | Median Reduction [95% CI] | Better / Worse / Tie (A3 vs A1) | Wilcoxon `p` | Arm 3 vs Arm 2: Paired Median Diff | Better / Worse / Tie (A3 vs A2) | Wilcoxon `p` |
| --- | ---: | ---: | :---: | ---: | ---: | :---: | ---: |
| `localization_tokens` | `-1,531.3` | `-2.9%` `[-47.8%, +29.0%]` | **17 / 7 / 0** | `0.1515` | **`-2,860.5`** (`-9.9%` med) | **18 / 6 / 0** | **`0.0291`** |
| `localization_tool_output_tokens` | `-1,960.3` | `-0.3%` `[-45.8%, +31.4%]` | **18 / 6 / 0** | `0.1074` | `-1,441.5` (`-5.2%` med) | 14 / 10 / 0 | `0.2897` |
| `localization_api_prompt_tokens` | `-8,351.8` | `-9.8%` `[-107.8%, +30.3%]` | **15 / 9 / 0** | `0.5457` | `-4,842.7` (`-1.6%` med) | 15 / 9 / 0 | `0.2292` |
| `localization_tool_calls` | `+2.00` | `-25.5%` `[-69.0%, +4.3%]` | 7 / 16 / 1 | `0.0085` | `+1.00` | 6 / 17 / 1 | `0.0912` |
| `file_hit_rate` | `+0.000` (`+0.007` mean) | — | 1 / 0 / 23 | N/A | `+0.000` | 0 / 0 / 24 | N/A |
| `task_success_rate` | `+0.000` (`-0.014` mean) | — | 1 / 2 / 21 | `1.0000` | `+0.000` (`-0.028` mean) | 1 / 2 / 21 | `0.7500` |
| `caller_miss_rate` (n=8) | `+0.000` (`-0.056` mean) | — | **2 / 0 / 6** | `0.5000` | `+0.000` (`-0.014` mean) | **1 / 0 / 7** | N/A |

### 4.3 Stratification by Task Category & Repository

| Slice | Tasks | Arm 1 Med Loc | Arm 2 Med Loc | Arm 3 Med Loc | Arm 3 vs Arm 1 (Med Loc) | Arm 3 vs Arm 1 (Med API) | Success (A1 / A2 / A3) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| **`修缺陷` (Bugfix)** | 8 | `10,811` | `10,521` | **`7,645`** | **`-29.3%`** | **`-29.1%`** | `0.96 / 1.00 / 1.00` |
| **`改接口` (Interface)** | 8 | `33,401` | `32,014` | **`21,634`** | **`-35.2%`** | **`-40.8%`** | `0.67 / 0.75 / 0.62` |
| **`加功能` (Feature)** | 8 | `29,574` | `37,322` | `33,641` | `+13.7%` | `+51.7%` | `0.96 / 0.88 / 0.92` |
| **`afsim-backend`** (637 files) | 19 | `15,363` | `15,607` | `15,380` | `+0.1%` (14W/5L) | — | `0.88 / 0.89 / 0.86` |
| **`marglot`** (~60 files, ZH docs) | 5 | `17,410` | `25,192` | `33,566` | `+92.8%` (3W/2L) | — | `0.80 / 0.80 / 0.80` |

---

## 5. Per-Task Results Table (All 24 Tasks, Mean Across 3 Repeats)

| ID | Repo | Category | Arm 1 Loc Tok | Arm 2 Loc Tok | Arm 3 Loc Tok | A3 vs A1 | A1 API Tok | A3 API Tok | File Hit (1/2/3) | Success (1/2/3) | Caller Miss (1/2/3) | A3 CK Use |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: | :---: | ---: |
| `B01` | `afsim-backend` | 修缺陷 | 9,280 | 6,306 | **7,225** | `-22.1%` | 29,900 | 20,670 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | — | 1.00 |
| `B02` | `afsim-backend` | 修缺陷 | 15,355 | 8,275 | **6,413** | **`-58.2%`** | 54,292 | 17,593 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | — | 1.00 |
| `B03` | `afsim-backend` | 修缺陷 | 7,689 | 12,550 | **7,668** | `-0.3%` | 29,061 | 27,247 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | — | 1.00 |
| `B04` | `afsim-backend` | 修缺陷 | 10,306 | 10,834 | **10,064** | `-2.3%` | 74,242 | 51,772 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | — | 1.00 |
| `B05` | `afsim-backend` | 修缺陷 | 13,002 | 12,695 | **11,736** | `-9.7%` | 55,931 | 48,457 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | — | 0.67 |
| `B06` | `afsim-backend` | 修缺陷 | 21,063 | 21,151 | 24,907 | `+18.2%` | 78,307 | 89,875 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | — | 1.00 |
| `B07` | `marglot` | 修缺陷 | 11,316 | 10,208 | **6,839** | **`-39.6%`** | 40,640 | 23,212 | 1.00 / 1.00 / 1.00 | 0.67 / 1.00 / 1.00 | — | 0.33 |
| `B08` | `afsim-backend` | 修缺陷 | 7,808 | 8,466 | **7,622** | `-2.4%` | 32,811 | 40,105 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | — | 1.00 |
| `F01` | `afsim-backend` | 加功能 | 118,632 | 108,220 | **93,805** | `-20.9%` | 1,346,241 | 1,079,041 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | — | 1.00 |
| `F02` | `afsim-backend` | 加功能 | 21,685 | 32,193 | 28,703 | `+32.4%` | 111,918 | 222,137 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | — | 1.00 |
| `F03` | `afsim-backend` | 加功能 | 6,924 | 10,833 | 9,836 | `+42.0%` | 54,381 | 158,805 | 1.00 / 1.00 / 1.00 | 1.00 / 0.67 / 1.00 | — | 1.00 |
| `F04` | `afsim-backend` | 加功能 | 15,363 | 23,109 | 15,380 | `+0.1%` | 76,412 | 59,889 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | — | 0.67 |
| `F05` | `marglot` | 加功能 | 37,464 | 25,192 | **33,715** | `-10.0%` | 179,456 | 219,882 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | — | 1.00 |
| `F06` | `marglot` | 加功能 | 17,410 | 42,451 | 33,566 | `+92.8%` | 87,797 | 179,287 | 1.00 / 1.00 / 1.00 | 0.67 / 0.33 / 0.33 | — | 0.67 |
| `F07` | `afsim-backend` | 加功能 | 86,268 | 90,444 | 92,551 | `+7.3%` | 933,525 | 1,358,953 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | — | 1.00 |
| `F08` | `afsim-backend` | 加功能 | 45,830 | 46,722 | **42,189** | `-7.9%` | 335,455 | 269,565 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | — | 1.00 |
| `I01` | `afsim-backend` | 改接口 | 12,673 | 12,669 | **10,269** | `-19.0%` | 40,972 | 38,312 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | 0.00 / 0.00 / 0.00 | 1.00 |
| `I02` | `afsim-backend` | 改接口 | 51,634 | 52,145 | **48,376** | `-6.3%` | 437,299 | 420,994 | 0.83 / 1.00 / 1.00 | 0.00 / 0.67 / 0.00 | 0.33 / 0.00 / 0.00 | 1.00 |
| `I03` | `afsim-backend` | 改接口 | 6,227 | 10,256 | **4,431** | **`-28.9%`** | 38,444 | 29,135 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | 0.00 / 0.00 / 0.00 | 0.67 |
| `I04` | `marglot` | 改接口 | 13,313 | 16,285 | **12,964** | `-2.6%` | 39,595 | 42,886 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | 0.00 / 0.00 / 0.00 | 1.00 |
| `I05` | `afsim-backend` | 改接口 | 41,407 | 47,743 | **24,921** | **`-39.8%`** | 322,200 | 189,543 | 1.00 / 1.00 / 1.00 | 0.67 / 0.67 / 0.33 | 0.11 / 0.11 / 0.00 | 1.00 |
| `I06` | `afsim-backend` | 改接口 | 63,229 | 52,681 | **39,263** | **`-37.9%`** | 731,976 | 312,913 | 1.00 / 1.00 / 1.00 | 0.00 / 0.00 / 0.00 | 0.00 / 0.00 / 0.00 | 1.00 |
| `I07` | `marglot` | 改接口 | 51,929 | 50,910 | 65,532 | `+26.2%` | 455,796 | 594,593 | 1.00 / 1.00 / 1.00 | 0.67 / 0.67 / 0.67 | 0.00 / 0.00 / 0.00 | 1.00 |
| `I08` | `afsim-backend` | 改接口 | 25,394 | 15,607 | **18,347** | **`-27.7%`** | 133,136 | 80,041 | 0.50 / 0.50 / 0.50 | 1.00 / 1.00 / 1.00 | 0.00 / 0.00 / 0.00 | 1.00 |

*(On `I08`, `file_hit_rate = 0.50` across all 3 arms reflects the agent opening `loader.py` first and starting edits before opening `errors.py` to add the new shared helper.)*

---

## 6. Failure & Regression Root-Cause Analysis (Principle 4)

Inspecting the 5 largest localization regressions (`F06`, `F03`, `F02`, `I07`, `B06`) and the 2 task-success regressions (`F06`, `I05`) reveals four concrete structural root causes:

1. **String-Registered Tools, Constants, and Data Registries Are Invisible to Symbol-Only Indexing (`F03`, `F06`, `B06`)**:
   - In `F03`, `"list_primitives_and_tactics"` is a string key registered inside a tool table in `statetree_tools.py`, not a Python function name. `codekeel orient "list_primitives_and_tactics"` missed it, adding `+2,508 B` and 2 wasted turns before the agent fell back to `rg`.
   - In `F06`, `"default"`, `"skeleton"`, and `"zh-en-sync"` are string literals inside a module-level dict `PRESETS` in `marglot/builtin.py`, while `marglot` docstrings are in Chinese. `orient "default plugin preset skeleton plugins config"` returned unrelated config/plugin files (`52,661` tokens in `r1`, `0.33` success vs `0.67` in Arm 1).
   - In `B06`, `"sealed_contact_v1"` is a format version string literal inside `checkpoint_motion.py`.
2. **Redundant `orient` + `rg`/`ls`/`find` Double-Work (`+2.0` Median Tool Calls, `p = 0.0085`)**:
   - Even when `codekeel orient` returned the exact target symbol on Turn 0 (`I07`: `AnnotationStore.set_read`; `F01`: `platforms_support.py`; `I05`: `add_state_or_transition`), the agent routinely issued `ls`, `find`, and repo-wide `rg` right afterward to "double-check" before reading the file. On small/easy tasks (`B03`, `B04`, `B08`, `F03`), `rg` alone is already `< 500 B`, so adding an extra `orient` round-trip plus `SKILL.md` (`429` tokens) cannot reduce tokens by 30%.
3. **Irreducible Convention-Reading Floor Dominates Feature Tasks (`加功能`)**:
   - On `F01` (~100k tokens), `F07` (~90k tokens), `F08` (~45k tokens), and `F02` (~25k tokens), locating the target file accounts for `< 10%` of pre-edit tokens; the remaining `90%+` is reading existing dataclasses, presets, schemas, and tests to conform to repo conventions before writing new code. A symbol/call map reduces *search waste*, not *comprehension reading* of large existing specs — unless cards surface compact field/schema summaries and direct test fixtures.
4. **Absence of `codekeel.yaml` & Cross-Lingual Docstring Mismatch (`marglot`)**:
   - Both repos ran with zero `codekeel.yaml` (`thesis`, `subsystems.claim`, `home`, `flows`, `objects`) and zero v2 notes (`Why`/`Invariant`/`Effects`/`Dispatches`). In `marglot`, module docstrings are Chinese while task prompts are English, weakening Tier-5 keyword recall compared to literal `rg`.

---

## 7. Concrete Map & Tool Improvements Required Before Re-Running M3

Per Principle 4, do **not** proceed to M5 rules. Next map iteration should address the exact gaps above before re-running the 24-task M3 gate:

1. **Index Module-Level Constants, Dataclass/Pydantic Fields, and String-Registered Identifiers (SQLite FTS5)**:
   - Extract top-level constant assignments (`PRESETS`, `ACTIONS`, `FORK_PRINCIPAL`), class/dataclass fields (`navigation_revision`), and string-literal registry keys (FastAPI routes, tool-registry names like `"list_primitives_and_tactics"`, format tags like `"sealed_contact_v1"`) into a lightweight searchable metadata column so `orient` resolves string-registered targets in 1 call instead of missing them.
2. **Single-Call Actionable `orient` Card (Eliminate `candidates -> orient -> read` Extra Hop)**:
   - When `orient` returns a ranked top candidate with a dominant score gap (or when `--expand` is used), include the top file's key symbol line ranges and direct `相关测试` paths right on the candidate response, and make L4 cards show dataclass/TypedDict fields and signature defaults so the agent doesn't need extra `rg` or full-file dumps.
3. **Expose CodeKeel via Native MCP Tool in Agent Trials (Not Only Bash Shell Wrapping)**:
   - In the CLI-via-`bash` harness, `codekeel` competed with `rg` inside the same `bash` tool. Testing the existing `codekeel mcp` stdio server as a first-class tool (and evaluating with a minimal `codekeel.yaml` authored at `C~1` as designed in Section 6) will isolate map value from shell-habit inertia.
4. **Calibrate Separate Evaluation Slices for Pure Search/Impact vs Comprehension Floor**:
   - Keep the 24-task full-workflow gate as the primary continuation bar, while also tracking *search-only tokens* (excluding target-file reads) alongside total pre-edit `localization_tokens` to distinguish search savings from irreducible code-comprehension reads.
