# CodeKeel (龙骨) M3 Paired Historical-Commit Evaluation Report (Round 1 & Round 2 / M3b)

Date: 2026-12-23  
Design Reference: [DESIGN_V2.md](../DESIGN_V2.md) (Principle 4, Section 5, Section 8.5, Section 9, Section 10)  
Base Verified M2 Commit: `46673e0` (`origin/main`)  
Harness: [scripts/eval_m3_paired.py](../../scripts/eval_m3_paired.py)  
Task Manifest: [m3_tasks_manifest.json](m3_tasks_manifest.json)  
Parent-Derived Repo Maps (M3b): [codekeel_afsim_backend.yaml](codekeel_afsim_backend.yaml), [codekeel_marglot.yaml](codekeel_marglot.yaml)  
Raw & Aggregated Data: [m3_paired_results.json](m3_paired_results.json)

---

## 1. Executive Summary & Section 9.2 Continuation Gate Verdict

> **Verdict: GATE NOT PASSED (BOTH ROUND 1 & ROUND 2 / M3b) — HOLD M5 RULES STAGE.**  
> Per `DESIGN_V2.md` Principle 4 (*"先证明有用，再加功能。第 9 节的对比试验不通过，就不继续加规则"*) and Section 9.2 (*"未达到时先分析失败任务并改地图，不进入规则阶段"*), `main` remains at verified M2 (`46673e0`) and all M3/M3b upgrades + benchmark artifacts are committed on branch `yangtaihong59/gramma`.

### Round 1 -> Round 2 (M3b) Progression at a Glance

Round-2 (M3b) implemented four general-purpose map upgrades derived from Round-1 failure analysis: (1) module-level `kind="const"` nodes + `read` edges and string-keyed registration aliases (`registered_name`), (2) parent-derived `codekeel.yaml` maps verified across all parent commits with zero answer leakage, (3) single-turn `主候选速览` candidate previews + `L2`/`L3` exact `path:Lstart-Lend` line ranges and tighter display caps, and (4) a sharpened slice-reading `skills/codekeel/SKILL.md`.

During Round-2 full execution (`216` planned runs), **`184/216` trials completed cleanly** across all **24/24 tasks** (`>= 1` valid repeat in every arm for every task) before the DeepSeek API account hit **`HTTP 402 insufficient_balance_error`** on the final **32 trials**. All `72/72` runs of the Round-2 8-task pilot (`pilot_m3b`) completed with `0` HTTP 402 errors. To ensure strict apples-to-apples statistical rigor without waiting for an API top-up, we report **all four slices** below: Round 1 (`216/216`), Round 2 Full Valid (`184/216`, all 24 tasks), Round 2 Strictly Balanced Equal-`k` (`150` runs, exact same repeat count `k_t` per arm on all 24 tasks), Round 2 Exact Matched `(task, rep)` Triples (`138` runs across 23 tasks), and Round 2 Complete Pilot (`72/72`, 8 tasks).

| Metric / Gate Criterion | Round 1 (`216/216`, 24 tasks) | Round 2 Valid (`184/216`, 24 tasks) | Round 2 Balanced Equal-`k` (`150` runs, 24 tasks) | Round 2 Pilot (`72/72`, 8 tasks) | Section 9.2 Bar |
| --- | --- | --- | --- | --- | --- |
| **Arm 3 Tool Adoption** | `91.7%` (66/72) | **`100.0%`** (62/62) | **`100.0%`** (50/50) | **`100.0%`** (24/24) | High usage |
| **Median `localization_tokens` (A3 vs A1)** | `16,864` vs `16,387` (`-2.9%`, `p=0.1515`) | **`15,001` vs `16,120`** (**`+6.9%` red**, **`p=0.0457`**) | **`14,126` vs `15,655`** (**`+9.8%` red**, **`p=0.0315`**) | **`12,174` vs `15,942`** (**`+23.6%` red**, `p=0.1094`) | `>= 30.0%` (**FAIL**) |
| **Median Pure Read-In Content Tokens (A3 vs A1)** | `16,435` vs `16,387` (`-0.3%`, `p=0.1074`) | **`14,522` vs `16,120`** (**`+9.9%` red**, **`p=0.0229`**) | **`13,647` vs `15,655`** (**`+12.8%` red**, **`p=0.0249`**) | **`11,695` vs `15,942`** (**`+26.6%` red**, `p=0.1094`) | Read-in cost |
| **Paired Median Diff `A3 - A1` (`loc_tok`)** | `-1,531` (17/24 better) | **`-2,078`** (16/24 better) | **`-2,788`** (16/24 better) | **`-4,302`** (5/8 better) | Lower is better |
| **Median `localization_tokens` (A3 vs A2)** | `16,864` vs `18,718` (`+9.9%`, `p=0.0291`) | **`15,001` vs `17,124`** (**`+12.4%`**, **`p=0.0126`**) | **`14,126` vs `17,124`** (**`+17.5%`**, **`p=0.0164`**) | **`12,174` vs `12,534`** (`+2.9%`, `p=0.0391`) | Beat A2 (**PASS**) |
| **Pre-Edit Tool Calls (A3 vs A1 median)** | `11.5` vs `9.2` (`p=0.0085`) | `10.8` vs `10.2` (`p=0.241`) | `10.4` vs `10.2` | **`7.3` vs `8.0`** | Fewer turns |
| **Cumulative API Prompt Tokens (A3 vs A1 med)** | `84,958` vs `77,359` (`-9.8%`) | `93,066` vs `77,031` (`-20.8%`) | **`71,873` vs `72,219`** (`+0.5%`) | **`54,187` vs `63,813`** (`+15.1%`, `p=0.0547`) | Explains turn floor |
| **`file_hit_rate` mean (A3 vs A1 / A2)** | `0.979` vs `0.972` / `0.979` | **`0.979`** vs `0.979` / `0.979` | **`0.979`** vs `0.979` / `0.979` | **`1.000`** vs `1.000` / `1.000` | `>= A1` (**PASS**) |
| **`task_success_rate` mean (A3 vs A1 / A2)** | `0.847` vs `0.861` / `0.875` | `0.792` vs `0.833` / `0.861` | `0.785` vs `0.826` / `0.854` | **`0.917`** vs `0.875` / `0.875` | `>= A1` (**FAIL** full) |
| **`caller_miss_rate` mean (8 interface tasks)** | **`0.000`** vs `0.056` / `0.014` | **`0.000`** vs `0.000` / `0.000` | **`0.000`** vs `0.000` / `0.000` | **`0.000`** vs `0.000` / `0.000` | Zero missed callers |
| **Overall Section 9.2 Gate** | **FAIL** (2/4) | **FAIL** (2/4) | **FAIL** (2/4) | **FAIL** (3/4) | **HOLD M5 RULES** |

### Highlights of What M3b Proved
1. **Statistically significant localization savings over BOTH baselines (`p < 0.05`)**: Moving from Round 1 (`p = 0.1515` vs Arm 1) to Round 2 (M3b) achieved statistically significant paired reductions against both Arm 1 (`p = 0.0457` on total `localization_tokens`, **`p = 0.0229`** on pure read-in content tokens; `p = 0.0315` / `p = 0.0249` on the strictly balanced equal-`k` 24-task subset) and Arm 2 (`p = 0.0126` full valid, `p = 0.0164` balanced).
2. **Feature-task regression (`加功能`) completely reversed**: Round 1's `+13.7%` localization regression on `加功能` flipped to **`-14.0%` (`-15.6%` pure read-in)** in Round 2. All three categories (`修缺陷 -18.9%`, `加功能 -14.0%`, `改接口 -19.5%`) now beat Arm 1 on localization tokens.
3. **100% tool adoption & zero caller misses**: Every single valid Arm 3 run (`62/62` full, `24/24` pilot) invoked `codekeel`, with **`0.000` caller miss rate** across all interface tasks.
4. **Why the strict 30% bar was still not met**: On 24 realistic tasks where 70–90% of pre-edit tokens are **reading the target file(s) and surrounding conventions/tests** (which an agent must read in all 3 arms), pure search-token savings of 40–70% translate to ~10–25% total pre-edit token reduction. Furthermore, on `marglot` (5 small tasks, Chinese docstrings vs English prompts), Arm 3 suffered a task-success drop (`0.60` vs `0.87` Arm 1 on `F06` and `I07`), whereas on the larger 637-file `afsim-backend` repo (19 tasks) Arm 3 beat Arm 1 on BOTH localization tokens (`-11.7%`) and task success (`0.84` vs `0.82`).

---

## 2. Experimental Protocol, Controls & HTTP 402 Audit (Section 9.1)

- **Repositories (2 real Python repos, cloned strictly read-only into `/tmp/codekeel_m3_eval/repos/`)**:
  1. `afsim-backend` (`backend/` + `mcp/`, ~637 Python files): 19 tasks (`B01–B06, B08`, `F01–F04, F07–F08`, `I01–I03, I05–I06, I08`).
  2. `marglot` (`yangtaihong59/marglot`, ~60 Python files, Chinese docstrings): 5 tasks (`B07`, `F05–F06`, `I04, I07`).
- **Parent-Derived `codekeel.yaml` Without Leakage (M3b Upgrade 2)**:
  - Authored [codekeel_afsim_backend.yaml](codekeel_afsim_backend.yaml) (16 architectural subsystems) and [codekeel_marglot.yaml](codekeel_marglot.yaml) (8 architectural subsystems) strictly from each repo's oldest parent commit (`8ee3bfc3` for `afsim-backend`, `42322370` for `marglot`).
  - Verified programmatically via `git cat-file -e <parent>:<path>` that 100% of `paths` exist in every task's parent commit `C~1`. Passed externally via `--config` in Arm 3's CLI wrapper so `ws/` stayed 100% identical across all 3 arms.
- **Controlled Agent Harness**:
  - `/home/user/.local/bin/pi -p --mode json --no-session --no-context-files --no-mcp --no-skills --no-extensions --no-prompt-templates --model deepseek/deepseek-flash --thinking low`, `MAX_TOOL_CALLS = 60`, `WALL_CLOCK_S = 900s`.
  - **Arm 1 (`grep_read`)**: Base prompt only (`context_tokens = 0`).
  - **Arm 2 (`static_manifest`)**: Base prompt + task-agnostic `C~1` directory tree & round-robin public signatures (`8,192 B` for `afsim-backend` ≈ `1,928` tokens; `3,072 B` for `marglot` ≈ `840` tokens — calibrated to Arm 3's measured per-repo upper bound).
  - **Arm 3 (`codekeel`)**: Base prompt + `skills/codekeel/SKILL.md` (`479` tokens) + `codekeel` CLI pointed at `C~1`'s `index.db` + parent `codekeel.yaml`.
  - **Anti-Tampering**: All test files reverted to `C~1`, agent-added tests removed, held-out commit tests overlaid from `C`, and `pytest` executed on all F2P and P2P tests.
- **HTTP 402 Balance-Exhaustion Audit (Round 2 `full_m3b`)**:
  - 184 of 216 interleaved runs completed cleanly (`63` Arm 1, `59` Arm 2, `62` Arm 3; total API cost `$3.8392`, plus `$1.4946` for the complete `72/72` M3b pilot).
  - The final **32 runs** (`9` Arm 1, `13` Arm 2, `10` Arm 3; 26 failing on turn 0 with `n_tool_calls = 0` and 6 aborting mid-run) terminated with `stopReason: "error"` and `HTTP 402: insufficient_balance_error`.
  - All 32 excluded runs are recorded verbatim in [m3_paired_results.json](m3_paired_results.json) under `excluded_402_runs`. Because execution order was shuffled across arms/tasks, every single one of the **24 tasks retained `>= 1` clean run in all 3 arms** (`7` tasks with `k = 3`, `12` tasks with `k = 2`, `5` tasks with `k = 1` equal repeats across arms).

---

## 3. Localization Cost Decomposition & Fixed `pi` Prompt Floor

Per Section 9.2 (*"首次修改前读入的 token 和工具调用次数"*), we decompose pre-edit localization cost into three distinct quantities so there is zero ambiguity between content read into context and provider-side turn-compounding overhead:

1. **Pure Read-In Content Tokens (`localization_tool_output_tokens`)**: Exact `o200k_base` token count of all tool outputs returned to the agent strictly before its first edit (`edit`, `write`, or bash file write).
2. **Total Localization Tokens (`localization_tokens = localization_tool_output_tokens + context_tokens`)**: Adds the arm's injected upfront orientation context (`0` for Arm 1, `~1,928`/`~840` for Arm 2 `manifest.md`, `479` for Arm 3 `SKILL.md`). This is the primary Section 9.2 continuation-gate metric.
3. **Cumulative API Prompt Tokens (`localization_api_prompt_tokens`) & Tool Calls (`localization_tool_calls`)**: Sum of provider-reported `input + cacheRead + cacheWrite` across all LLM turns up to and including the turn issuing the first edit.
   - **Fixed Per-Turn `pi` Prompt Floor**: Across Arm 1 valid runs (`context_tokens = 0`), turn-0 prompt size alone has a median of **`1,961` tokens** (the `pi` harness system prompt + built-in tool JSON schemas + task prompt). Every extra tool-call turn re-sends that `1,961`-token floor plus all prior history (and Arm 3's `479`-token skill = `~2,440` tokens/turn floor). Consequently, whenever Arm 3 adds 1–2 turns (e.g. `orient` followed by `read`), cumulative API prompt tokens rise disproportionately even when pure read-in content tokens drop (`-9.9%` to `-12.8%`). Conversely, where `orient` eliminates multi-turn `rg` loops (`B02`: `2.0` vs `6.0` calls; `B04`: `8.0` vs `10.3`; `I05`: `15.0` vs `19.0`; `I06`: `19.7` vs `25.0`), cumulative API prompt tokens plunge `-35%` to `-84%`.

---

## 4. Round 2 (M3b) Statistical Results & Uncertainty Intervals

All metrics are averaged per task across valid repeats first, then paired across tasks. Confidence intervals are 95% paired bootstrap CIs (`10,000` resamples); `p`-values are two-sided Wilcoxon signed-rank tests.

### 4.1 Full Valid Dataset (`184/216` runs, All 24 Tasks)

| Metric | Arm 1 (`grep_read`, n=63) | Arm 2 (`static_manifest`, n=59) | Arm 3 (`codekeel`, n=62) | A3 vs A1 Paired Diff / Red [95% CI], `p` | A3 vs A2 Paired Diff / Red, `p` |
| --- | --- | --- | --- | --- | --- |
| **`localization_tokens`** med [CI] | `16,119.9` `[12,343, 29,873]` | `17,124.0` `[10,011, 37,066]` | **`15,000.7`** `[9,915, 24,392]` | `-2,078.2` / **`+6.9%`** `[-5.4%, +37.9%]`, **`p=0.0457`** (16/8) | `-2,611.0` / **`+12.4%`**, **`p=0.0126`** (17/7) |
| **Pure Read-In Tokens** med | `16,119.9` | `15,733.5` | **`14,521.7`** | `-2,557.2` / **`+9.9%`** `[-2.3%, +39.7%]`, **`p=0.0229`** (17/7) | `-1,196.7` / `+7.7%`, `p=0.2292` |
| **Pre-Edit Tool Calls** med | `10.2` | **`8.8`** | `10.8` | `+1.0` / `-6.6%`, `p=0.2413` | `+1.3` / `-22.6%` |
| **Cumulative API Prompt** med | `77,031` | **`70,515`** | `93,066` | `-4,406` / `-20.8%`, `p=1.000` (13/11) | `-3,465` / `-32.0%` |
| **`file_hit_rate`** mean (med) | `0.979` (`1.000`) | `0.979` (`1.000`) | **`0.979`** (`1.000`) | `+0.000` (0W/0L/24T) | `+0.000` (0W/0L/24T) |
| **`task_success_rate`** mean (med) | `0.833` (`1.000`) | **`0.861`** (`1.000`) | `0.792` (`1.000`) | `-0.042` mean (1W/3L/20T, `p=0.750`) | `-0.069` mean |
| **`caller_miss_rate`** mean (n=8) | `0.000` | `0.000` | **`0.000`** | `0.000` | `0.000` |
| **`codekeel_adoption_rate`** | `0.0%` | `0.0%` | **`100.0%`** (62/62) | — | — |

### 4.2 Strictly Balanced Equal-`k` Paired Subset (`150` runs: `50` per arm across All 24 Tasks)

*(For each task `t`, `k_t = min(valid_runs[t][arm])` across all 3 arms, selecting matched repeat indices first: `k=3` on 7 tasks, `k=2` on 12 tasks, `k=1` on 5 tasks.)*

| Metric | Arm 1 (`n=50`) | Arm 2 (`n=50`) | Arm 3 (`n=50`) | A3 vs A1 Paired Diff / Red [95% CI], `p` | A3 vs A2 Paired Diff / Red, `p` |
| --- | --- | --- | --- | --- | --- |
| **`localization_tokens`** med [CI] | `15,655.2` `[12,386, 29,873]` | `17,124.0` `[10,272, 37,066]` | **`14,125.7`** `[9,915, 26,470]` | `-2,787.5` / **`+9.8%`** `[-5.4%, +40.1%]`, **`p=0.0315`** (16/8) | `-2,930.2` / **`+17.5%`**, **`p=0.0164`** (17/7) |
| **Pure Read-In Tokens** med | `15,655.2` | `15,733.5` | **`13,646.7`** | `-3,266.5` / **`+12.8%`** `[-2.1%, +41.9%]`, **`p=0.0249`** (16/8) | `-1,390.8` / `+13.3%` |
| **Pre-Edit Tool Calls** med | `10.2` | **`8.8`** | `10.4` | `+0.5` | `+1.3` |
| **Cumulative API Prompt** med | `72,219` | **`70,515`** | `71,873` | `-4,982` / **`+0.5%`**, `p=0.8115` (13/11) | `-5,101` |
| **`file_hit_rate`** / **`success`** mean | `0.979` / `0.826` | `0.979` / **`0.854`** | `0.979` / `0.785` | `0.000` / `-0.042` | `0.000` / `-0.069` |

*(Exact `(task, rep)` matched-triples check: `46` triples = `138` runs across `23/24` tasks confirms the same direction — Arm 3 pure read-in `14,710.0` vs Arm 1 `15,891.3` [`+7.4%`, `p=0.0384`, 16/23 better] and total `loc_tok` `15,189.0` vs Arm 2 `17,512.0` [`+13.3%`, `p=0.0163`, 17/23 better].)*

### 4.3 Category & Repository Stratification (Round 1 vs Round 2 Valid `184/216`)

| Slice (Tasks) | R1 A3 vs A1 Med Loc | R2 A1 Med Loc | R2 A2 Med Loc | R2 A3 Med Loc | **R2 A3 vs A1 Med Loc** | **R2 A3 vs A1 Pure Read-In** | **R2 A3 vs A1 Med API** | R2 Success (A1/A2/A3) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| **`修缺陷`** (8) | `-29.3%` | `9,780` | `9,288` | **`7,933`** | **`-18.9%`** | **`-23.8%`** | **`-18.4%`** | `0.96 / 0.96 / 0.92` |
| **`加功能`** (8) | `+13.7%` | `29,024` | `32,229` | **`24,970`** | **`-14.0%`** | **`-15.6%`** | `+18.0%` | `0.96 / 0.85 / 0.88` |
| **`改接口`** (8) | `-35.2%` | `26,743` | `28,205` | **`21,527`** | **`-19.5%`** | **`-21.3%`** | **`-35.4%`** | `0.58 / 0.77 / 0.58` |
| **`afsim-backend`** (19) | `+0.1%` | `16,348` | `11,081` | **`14,439`** | **`-11.7%`** | — | — | `0.82 / 0.86 /` **`0.84`** |
| **`marglot`** (5) | `+92.8%` | `15,891` | `26,559` | `16,742` | `+5.4%` | — | — | `0.87 / 0.87 / 0.60` |

---

## 5. Round 2 (M3b) Per-Task Results Table (All 24 Tasks, `184/216` Valid Runs)

| ID | Repo | Cat | Valid `n` (1/2/3) | A1 Loc | A2 Loc | A3 Loc | A3 vs A1 (Loc) | A1 vs A3 Read-In | A1 vs A3 API | Calls (1/3) | Hit (1/2/3) | Suc (1/2/3) |
| --- | --- | --- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: | :---: |
| `B01` | `afsim-backend` | 修缺陷 | 3/3/3 | 8,287 | 8,941 | 9,725 | `+17.4%` | `8,287` / `9,246` | `30k` / `43k` | 3.7 / 6.0 | 1.0/1.0/1.0 | 0.67/0.67/0.33 |
| `B02` | `afsim-backend` | 修缺陷 | 3/2/3 | 14,859 | 9,636 | **4,309** | **`-71.0%`** | `14,859` / **`3,830`** | `76k` / **`12k`** | 6.0 / **2.0** | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `B03` | `afsim-backend` | 修缺陷 | 3/2/1 | 5,820 | 8,418 | 9,915 | `+70.4%` | `5,820` / `9,436` | `22k` / `43k` | 4.0 / 6.0 | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `B04` | `afsim-backend` | 修缺陷 | 3/3/3 | 9,828 | 10,519 | **8,301** | `-15.5%` | `9,828` / **`7,822`** | `58k` / **`35k`** | 10.3 / **8.0** | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `B05` | `afsim-backend` | 修缺陷 | 2/3/3 | 12,386 | 9,834 | **7,565** | **`-38.9%`** | `12,386` / **`7,086`** | `59k` / **`37k`** | 9.0 / **7.3** | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `B06` | `afsim-backend` | 修缺陷 | 3/3/3 | 26,009 | 19,949 | **14,439** | **`-44.5%`** | `26,009` / **`13,960`** | `83k` / `85k` | 10.0 / 10.3 | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `B07` | `marglot` | 修缺陷 | 3/2/3 | 9,732 | 8,919 | **5,966** | **`-38.7%`** | `9,732` / **`5,487`** | `30k` / **`23k`** | 4.0 / 4.3 | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `B08` | `afsim-backend` | 修缺陷 | 3/2/3 | 8,640 | 8,229 | **6,270** | **`-27.4%`** | `8,640` / **`5,791`** | `30k` / **`26k`** | 5.3 / **4.7** | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `F01` | `afsim-backend` | 加功能 | 3/2/2 | 103,288 | 108,704 | 129,008 | `+24.9%` | `103k` / `129k` | `974k` / `1.67M` | 34.3 / 57.5 | 1.0/1.0/1.0 | 1.00/0.50/1.00 |
| `F02` | `afsim-backend` | 加功能 | 3/3/3 | 28,175 | 27,392 | **22,282** | **`-20.9%`** | `28,175` / **`21,803`** | `185k` / **`114k`** | 14.7 / 15.7 | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `F03` | `afsim-backend` | 加功能 | 3/3/3 | 8,291 | 10,272 | 10,319 | `+24.5%` | `8,291` / `9,840` | `66k` / `102k` | 7.7 / 11.0 | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `F04` | `afsim-backend` | 加功能 | 2/2/3 | 14,558 | 16,736 | 15,562 | `+6.9%` | `14,558` / `15,083` | `67k` / **`62k`** | 8.0 / 9.0 | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `F05` | `marglot` | 加功能 | 3/3/3 | 29,873 | 37,066 | **27,657** | `-7.4%` | `29,873` / **`27,178`** | `159k` / `292k` | 12.0 / 16.3 | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `F06` | `marglot` | 加功能 | 3/3/3 | 15,891 | 26,559 | 16,742 | `+5.4%` | `15,891` / `16,263` | `78k` / `105k` | 5.7 / 14.3 | 1.0/1.0/1.0 | 0.67/0.33/0.00 |
| `F07` | `afsim-backend` | 加功能 | 3/3/1 | 74,635 | 84,308 | 86,731 | `+16.2%` | `74,635` / `86,252` | `788k` / `1.29M` | 25.3 / 44.0 | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `F08` | `afsim-backend` | 加功能 | 3/3/2 | 40,291 | 39,511 | **38,350** | `-4.8%` | `40,291` / **`37,872`** | `294k` / `313k` | 15.3 / 19.5 | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `I01` | `afsim-backend` | 改接口 | 2/3/2 | 16,348 | 11,081 | **11,907** | **`-27.2%`** | `16,348` / **`11,428`** | `56k` / **`47k`** | 12.0 / **10.5** | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `I02` | `afsim-backend` | 改接口 | 2/2/3 | 56,463 | 56,660 | **41,404** | **`-26.7%`** | `56,463` / **`40,925`** | `470k` / **`421k`** | 25.5 / **24.3** | 1.0/1.0/1.0 | 0.00/0.50/0.00 |
| `I03` | `afsim-backend` | 改接口 | 1/2/2 | 5,814 | 9,044 | **4,134** | **`-28.9%`** | `5,814` / **`3,654`** | `35k` / **`31k`** | 5.0 / 6.5 | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `I04` | `marglot` | 改接口 | 2/2/3 | 13,149 | 17,512 | 13,366 | `+1.6%` | `13,149` / **`12,887`** | `29k` / `43k` | 5.0 / 7.3 | 1.0/1.0/1.0 | 1.00/1.00/1.00 |
| `I05` | `afsim-backend` | 改接口 | 2/3/3 | 30,873 | 38,897 | **24,392** | **`-21.0%`** | `30,873` / **`23,913`** | `397k` / **`204k`** | 19.0 / **15.0** | 1.0/1.0/1.0 | 0.00/0.67/**0.67** |
| `I06` | `afsim-backend` | 改接口 | 3/1/3 | 52,354 | 54,868 | **37,981** | **`-27.5%`** | `52,354` / **`37,502`** | `452k` / **`278k`** | 25.0 / **19.7** | 1.0/1.0/1.0 | 0.00/0.00/0.00 |
| `I07` | `marglot` | 改接口 | 3/3/2 | 46,947 | 52,863 | **46,021** | `-2.0%` | `46,947` / **`45,542`** | `324k` / `557k` | 17.7 / 29.0 | 1.0/1.0/1.0 | 0.67/1.00/0.00 |
| `I08` | `afsim-backend` | 改接口 | 2/1/2 | 22,612 | 10,011 | **18,662** | `-17.5%` | `22,612` / **`18,184`** | `160k` / **`109k`** | 15.0 / **11.5** | 0.5/0.5/0.5 | 1.00/1.00/1.00 |

---

## 6. Root-Cause Diagnosis & Lessons Learned (Principle 4)

1. **Why M3b achieved statistically significant savings (`p = 0.0229–0.0457`) yet still fell short of the `-30%` overall bar**:
   - **Irreducible comprehension floor**: On tasks with `>= 40k` localization tokens (`F01`, `F07`, `F08`, `I02`, `I07`), `codekeel` locates the target file in 1 turn (`~1.5 KB`), yet the agent still must read 30–100 KB of existing schemas, presets, and test fixtures to understand conventions before editing. On easy 1-file tasks (`B03`, `F03`), `rg` takes `< 500 B`, leaving almost no search overhead to compress.
   - **Small-repo / cross-lingual drag (`marglot`, 5 tasks)**: On `marglot` (~60 files, Chinese docstrings vs English prompts), `rg` is nearly free while extra `codekeel` turns increased turn count and hurt `F06` (`0/3` pass in Arm 3 vs `2/3` Arm 1) and `I07` (`0/2` vs `2/3`). On the larger 637-file `afsim-backend` repo (19 tasks), Arm 3 won on BOTH localization tokens (`-11.7%`) and task success (`0.84` vs `0.82`).
   - **Per-turn `pi` prompt floor (`1,961` tokens/turn)**: Running `codekeel` via shell commands inside `bash` adds a `~2.4k`-token turn tax whenever the agent splits `orient` and `read` across separate turns instead of calling a native MCP tool or reading slices in parallel.
2. **Concrete Next Steps Before Re-Testing M3 / Advancing to M5**:
   - Evaluate CodeKeel over **native stdio MCP** (`codekeel mcp`) with multi-tool parallel calls so `orient` does not incur an extra sequential `bash` round-trip penalty against `rg`.
   - Enrich `L4` class/constant cards with compact **dataclass/Pydantic field schemas** and **canonical example usage snippets** (bounded within 4 KiB) to cut comprehension-reading tokens on `加功能` tasks (`F01`, `F07`, `F08`).
   - Top up the DeepSeek API balance (or test with a second strong coding model such as Claude/Gemini) and complete full 3-repeat runs across all 24 tasks to remove the 32-trial 402 truncation and verify whether `task_success_rate` parity (`>= Arm 1`) holds once `marglot` `F06`/`I07` variance settles.
