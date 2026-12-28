"""Build docs/benchmarks/m3_tasks_manifest.json from screening results + hand-written prompts."""
import glob
import json
import sys
from pathlib import Path

AF_HINT = "`cd backend && python -m pytest tests/<path> -q` (use -k to narrow)"
MG_HINT = "`python -m pytest tests/<file> -q` from the repository root"

T = [
 # id, repo, commit, test-file filter, category, pilot, prompt, required_callers
 ("B01", "afsim-backend", "d7466fa4", None, "修缺陷", True,
  ("The UI remote-control broker accepts an 'applied' acknowledgement for a replayed command even when the client has already "
   "reported a newer navigation state (a heartbeat with a higher navigation_revision). The stale acknowledgement then overwrites "
   "the client's newer state. Fix it: when an ack with status 'applied' carries a state whose navigation_revision is lower than the "
   "navigation_revision currently stored for that client, reject it with a ValueError whose message contains 'superseded' "
   "(for example 'UI navigation superseded before acknowledgement'), and leave both the stored client record and the stored command "
   "record unchanged."), []),
 ("B02", "afsim-backend", "4af0e4fa", None, "修缺陷", True,
  ("Declarative tactic packs (JSON FSM recipes loaded as declarative tactic packs) accept transitions whose id is blank (\"\" or only "
   "whitespace) and accept duplicate transition ids inside the same pack, silently producing ambiguous graphs. Required: after "
   "stripping whitespace, every transition id must be non-empty and unique within the pack declaration. A missing id still defaults "
   "to tr_<n> (1-based position) and that default also takes part in duplicate detection. Violations must raise ValueError before "
   "the pack is registered; the message must contain the pack id and the location: the transition position such as '#1' for a blank "
   "id, or the duplicated id itself (e.g. 'next', 'tr_1') for a duplicate."), []),
 ("B07", "marglot", "a3aa6393", None, "修缺陷", True,
  ("Problems in the UI page-control SSE hub (pages connect with a client id and receive commands over SSE): (1) when a page "
   "reconnects with the same client id, the old SSE stream coroutine is never woken and keeps holding a connection slot; "
   "(2) a closing page can report {\"disconnect\": true} through the existing client report endpoint, but the report is ignored. "
   "Required: on connect with an already registered client id, put a None sentinel into the old client's queue so its stream ends "
   "immediately; the old stream's later cleanup must not unregister the new connection. When a report with disconnect=true "
   "arrives, wake that client's stream with a None sentinel and unregister it. Repeated disconnect reports, or reports for unknown "
   "clients, must be idempotent (no exception, HTTP 200 with {\"ok\": true})."), []),
 ("F01", "afsim-backend", "33d9b649", None, "加功能", True,
  ("Add a new built-in non-combat civilian platform with catalog key CIVIL_VAN (Chinese label 民用厢式汽车, short label 民用厢式车) to the "
   "platform catalog. It is a mobile land vehicle (mover WSF_GROUND_MOVER, not static), non-combatant and unarmed, with no sensors, "
   "weapons or processors; maximum and cruise speed 8.0 m/s, turn rate 20 deg/s, soft-skin protection, zero base target value, "
   "neutral-logistics visuals (Truck icon, land-truck visual model, default tag CIVVAN). It must resolve from the import aliases "
   "'civil-van', '民用厢式车' and '民用厢式汽车', have no offensive slots in its capability manifest, and appear in the rendered WSF ground "
   "platform library with 'mover WSF_GROUND_MOVER' and without sensor or weapon lines. Follow how the existing neutral/civilian "
   "support platforms are declared."), []),
 ("F02", "afsim-backend", "ca0af495", None, "加功能", True,
  ("Document import with purpose 'import_only' still writes a scenario when the compiled document contains unresolved duty-shift "
   "handovers, for example '乙班接替甲班值班。' with no time window, a conditional handover ('若确认，…'), a handover table with a missing "
   "incoming party, or an ambiguous outgoing party. Required: during import-only source preparation, every unresolved handover row "
   "adds one blocker per reason in the form 'unresolved_handover:<comma-joined source paragraph numbers>:<reason>', so the import is "
   "refused (ValueError mentioning blockers) and the pending list shows entries such as '1/duty.md:unresolved_handover:6:missing_window'. "
   "Exception: a phase title line that only mentions a rotation (its clause equals the source line of a compiled phase and its reasons "
   "are exactly missing_window, missing_incoming and missing_outgoing) is not a blocker."), []),
 ("I01", "afsim-backend", "3ae3cb85", None, "改接口", True,
  ("Uploaded v2 scenario preflight/migration breaks when equipment references an unknown catalog platform: the migration's draft "
   "completion step always derives a default state tree from platform facts, but an unresolved platform has no facts, so tree "
   "derivation fails or borrows a wrong platform. Change the draft-completion API: `complete_migrated_draft` must accept a "
   "keyword-only boolean `derive_tree` (default True); when False it keeps the existing stateTree (or none) instead of deriving one. "
   "Update every caller in the uploaded-scenario migration path so it passes derive_tree=False whenever any unknown catalog reference "
   "of kind 'platform' was found (the draft and the unknown-reference audit must still be returned), and True otherwise."),
  ["backend/src/afsim_mcp/core/scenario/scenario_ir/json_preflight.py"]),
 ("I02", "afsim-backend", "95f6a0e0", None, "改接口", True,
  ("GET /api/runs/{rid}/contacts (also with &view=inspector) cannot distinguish a well-formed run id that has no SQLite run record "
   "(orphan projection files on disk) from an invalid id. Required: a well-formed run id without a record returns 404 with error code "
   "'not_found' ('Unknown run_id'); an invalid id still returns 400 'invalid_request'; SQLite/OS errors while reading run metadata "
   "return 409 'evidence_unavailable'. No response may contain contacts or leak other run ids. Refactor the read-only run-record "
   "helper API: provide a variant that returns None only for an absent record (invalid ids and conflicting recording origins still "
   "raise), keep the existing strict helper (it raises ValueError('Unknown run_id') when the record is missing) implemented on top of "
   "it for callers that need it, and update the HTTP contacts route to use the None-returning variant before serving contacts."),
  ["backend/src/afsim_mcp/interfaces/delivery/http/http_run_api.py"]),
 ("I04", "marglot", "68cc9edb", "test_remote.py", "改接口", True,
  ("Rename the UI page-control action 'morning' (opens the brief layout: brief list on the left, the first brief awaiting a user "
   "decision on the right) to 'briefs' everywhere it is accepted: the set of allowed page-control actions, the `marglot ui` CLI subcommand "
   "(`python -m marglot ui briefs [--workspace N]`, same --workspace 1-9 option and help text adapted) and the mapping from CLI "
   "arguments to command arguments, so `marglot ui briefs --workspace 5` reaches the page as action 'briefs' with {\"workspace\": 5}. "
   "'morning' must no longer be accepted."),
  ["marglot/ui_cli.py"]),
 ("B03", "afsim-backend", "a0d1bf49", None, "修缺陷", False,
  ("compile_dossier accepts a pre-decoded source document whose table blocks carry a per-cell source map (cell_sources) that does "
   "not match the table shape (missing or extra rows, missing or extra columns), which silently misattributes provenance. Required: "
   "when compiling a pre-decoded document, any SourceTable with non-empty cell_sources whose per-row lengths differ from the lengths "
   "of its rows must raise ValueError('Table cell sources do not match row and column counts') before compilation. Ragged tables are "
   "valid as long as the source map matches them row by row."), []),
 ("B04", "afsim-backend", "521afdbe", None, "修缺陷", False,
  ("In the CLI chat bridge, 'artifact_scenario' stream events update the turn's artifact scenario history. The scenario 'hash' is "
   "lost: a non-blank string 'hash' in an event must be stored (whitespace-stripped), blank hashes are ignored, and later partial "
   "updates (payload with scenarioId and only some fields) must keep the existing title/version/status/hash unless the event carries a "
   "new value for that field. The stream parser's de-duplication of emitted artifact scenarios must also take the hash into account "
   "(key = version, status, hash) so a hash change is emitted again."), []),
 ("B05", "afsim-backend", "027f70d2", None, "修缺陷", False,
  ("Importing a scenario IR ('ir_imported') commits the new version first and then appends a trajectory event to the JSONL "
   "trajectory log. If that append fails (e.g. OSError ENOSPC, or an error raised after the record was already flushed), the "
   "exception propagates, so the caller sees a failed import and may replay it although the import is committed. Required: for event "
   "type 'ir_imported' only, a failure while recording the trajectory event after the commit must not raise; return the normal "
   "committed receipt and log exactly one warning containing 'ir_trajectory_append_failed' with committed=true, scenarioId, version, "
   "hash, event type, the exception type name and its errno (formatted like 'errno=5'). Never replay the event or the import. Other "
   "event types keep raising."), []),
 ("B06", "afsim-backend", "2f31bdd4", None, "修缺陷", False,
  ("Fork/resume compilation from sealed contact checkpoints trusts remaining routes from sealed_contact_v1 records, although v1 records "
   "only store waypoint switch criteria and not the mover's native end-of-path behavior: STOP, EXTRAPOLATE and REMOVE produce "
   "indistinguishable payloads, and an out-of-band end_of_path_action placed in the checkpoint route can 'upgrade' the record. "
   "Required: when the trusted remaining route is built from a sealed v1 record, always reject it with UntrustedSealedContact whose "
   "message contains 'terminal behavior' (e.g. 'Sealed route lacks native terminal behavior for <platform>'), so "
   "compile_fork_resume_bundle fails before the child input directory is created. Never guess a terminal action from the final speed, "
   "switch values, static input or later samples."), []),
 ("B08", "afsim-backend", "54b58976", None, "修缺陷", False,
  ("Catalog resolution of platform facts normalizes the mover kind (for example 'WSF_GROUND_MOVER' becomes 'ground'), but blackboard "
   "role binding needs the original WSF mover identifier. Required: resolved platform facts must carry mover_kind equal to the "
   "template's exact mover_type string (e.g. 'WSF_GROUND_MOVER'), or 'static' when the template has no mover type."), []),
 ("F03", "afsim-backend", "c0aa5219", None, "加功能", False,
  ("The 'list_primitives_and_tactics' introspection tool must honour its max_bytes budget exactly. Required: (1) the reported "
   "byte_size equals the exact UTF-8 length of the final compact JSON payload (json.dumps(..., ensure_ascii=False, "
   "separators=(',', ':'))), accounting for the width of the byte_size field itself, and returned_pack_count, "
   "returned_primitive_count and byte_size are reserved in the payload before deciding which records fit; (2) if the payload is still "
   "over budget, replace capabilityManifest.intercept_capable_platforms by intercept_capable_platform_count (its length); (3) if it is "
   "still over budget (e.g. a very long UTF-8 search filter), replace the echoed filters with {'max_bytes': budget}. A call with "
   "max_bytes=2048 must return byte_size <= 2048 and truncated=True."), []),
 ("F04", "afsim-backend", "52df63ae", None, "加功能", False,
  ("Duty-shift transfer (交接班) extraction collects civilian duty roster declarations (e.g. '值班组：丁班') only from document paragraphs. In Word "
   "(.docx) documents, declarations inside table cells are ignored, so a second declaration in a table does not make references "
   "ambiguous, and a unique declaration in a cell is not bound. Required: for docx sources, also collect roster declarations from table "
   "cells, but only when the cell text is a complete declaration and the cell comes from exactly one original Word paragraph (its "
   "cell source entry has a single paragraph number); record it under that paragraph number (P<n>) exactly like paragraph "
   "declarations."), []),
 ("F05", "marglot", "b6ff86f2", "test_diff_cache.py", "加功能", False,
  ("The paragraph diff API (GET /api/papers/<paper>/para-diff?para=<id>&base=HEAD, used for annotations) returns no useful diff when "
   "the annotated paragraph was deleted from the manuscript after the annotation, including headings that have no explicit paragraph "
   "marker. Required: if the requested paragraph no longer exists but existed in the base version, return a diff that shows it as "
   "deleted: changed == {'zh': 'deleted', 'en': 'deleted'} and the diff HTML contains the original text inside <del> markup."), []),
 ("F06", "marglot", "8faf5028", "test_plugins.py", "加功能", False,
  ("New papers should get the argument-skeleton plugin ('skeleton') enabled by default. The 'default' plugin preset must be, in this "
   "order: builds, skeleton, zh-en-sync, sync-badges, evidence, evidence-ui, round-events, block-edit, style-memory. A fresh paper "
   "without a [plugins] config section must then list skeleton among enabled/default plugins."), []),
 ("F07", "afsim-backend", "0709bd1b", None, "加功能", False,
  ("When a checked scenario is built from a dossier, members are grouped by element id and one L1 tactic pack is auto-selected per "
   "element group, so a mixed element (e.g. fighters and attack helicopters sharing an element id) gets a wrong pack, and members whose "
   "tactical role cannot be bound are silently dropped. Required: bind every participating member (mobile, or having default mounts; "
   "unarmed fixed facilities stay out) individually through the existing state-tree instance binding, using projected instance facts "
   "of the force rows. If a member cannot be bound, return (None, report) with valid=False, empty schemaErrors and exactly one semantic "
   "error carrying the binding error fields plus path '/expanded_entities/<index>/tactical_role' and sourceRef 'oob:<group_id>' "
   "(details include entity_id). L2 nodes then group members by (element id, selected L1 pack), so each member appears exactly once "
   "with the L1 pack selected for it."), []),
 ("F08", "afsim-backend", "bb9bc223", None, "加功能", False,
  ("Creating a custom catalog platform derived from a built-in non-combatant (civilian) base without a suite_key should inherit the "
   "base's resolved configuration exactly; currently a domain preset suite is applied and adds unrelated equipment before the "
   "resolved mounts. Required: for non-combatant built-in bases with no suite_key, build the suite from the base itself (its key, "
   "signatures, comm_key and track_processor) so the created template equals the base template except for its key and the capability "
   "manifest equals the base's except platform_key. If suite_key is present but not a registered suite (None, '', unknown, False, []), "
   "raise the catalog CRUD error 'invalid_suite' mentioning suite_key before anything is written. An explicit valid suite_key still "
   "works, and an unknown base key is still rejected (error mentions base_catalog_key)."), []),
 ("I03", "afsim-backend", "37ee06e6", None, "改接口", False,
  ("The fork principal context variable FORK_PRINCIPAL (a ContextVar[tuple[str, str] | None] bound only for the duration of a tool "
   "call) is defined in the fork command application module, but the application tool registry package must share it without "
   "importing the fork module. Move its definition into the application tool registry package (export it from the package and list "
   "it in __all__) and change the fork command module to import that object and re-export it (declare an explicit __all__ that "
   "includes FORK_PRINCIPAL and the module's public classes/functions), so both import paths refer to the identical ContextVar."),
  ["backend/src/afsim_mcp/application/app/fork_command.py"]),
 ("I05", "afsim-backend", "cb2bed83", None, "改接口", False,
  ("The state-tree edit tool accepts null or coerced transition priorities. Required: in the tool's FSM transition payload, priority "
   "is an optional integer 1..100 (JSON schema type 'integer', not in 'required'), defaulting to 10 when a transition is created; a "
   "supplied value must be a real int in range, so None/null, booleans, strings, floats (even 1.0) and out-of-range values are rejected "
   "by validation located at (transition, priority). A null priority must produce a message telling the caller to omit the field: the "
   "shared priority check raises \"<context> priority 必须是 1..100 的整数，不能为 null。如不指定，请省略 priority 字段。\". The "
   "state-tree persistence path (add_state_or_transition) and the transition-spec validation function must apply the same shared check whenever the "
   "'priority' key is present (including None), raising ValueError that mentions the transition id and 'priority'. Editing an existing "
   "transition without a priority field keeps its existing priority."),
  ["backend/src/afsim_mcp/application/tool_registry/statetree_tools.py",
   "backend/src/afsim_mcp/core/tactics/statetree/store.py",
   "backend/src/afsim_mcp/core/tactics/statetree/validator.py"]),
 ("I06", "afsim-backend", "22ebb2e9", None, "改接口", False,
  ("Agent chat turn admission can leave a durable 'queued' event in the session ledger when the following snapshot save fails, and "
   "later retries pick an arbitrary receipt. Required: (1) retry lookup by client_request_id raises TurnRequestConflict when several "
   "receipts exist for the same request id, unless exactly one is 'completed' and not incomplete, all others are 'interrupted', and none "
   "has write_outcome_unknown; a differing request_hash always conflicts. (2) Extend the turn-admission store protocol with an "
   "operation that closes a durably queued but unpublished turn (append a terminal 'done' event with status 'interrupted' and message "
   "'Turn was not enqueued'); the admission queue calls it when appending the queued event or saving the session fails, then re-raises "
   "the original error. Implement it in the append-only session store: a secondary storage failure must not mask the original error; "
   "unpublished queued turns are shown as interrupted when sessions are read (and repaired on a writable rebuild); a stale cached "
   "snapshot that misses durable turns or receipts in the ledger must trigger a rebuild from the ledger instead of authorizing a new "
   "execution."),
  ["mcp/src/afsim_mcp/interfaces/mcp/agent/session_store.py"]),
 ("I07", "marglot", "b6ff86f2", "test_remote.py", "改接口", False,
  ("Add `--all` to `marglot reads mark` (mutually exclusive with --para; mark requires one of them): it marks every body paragraph of "
   "the current document that is unread or changed since it was read (block rows that are not deleted, have zh or en text, and whose "
   "current zh/en sha differs from the stored read mark) in one atomic batch with a single git read snapshot; the JSON output includes "
   "\"marked\": <count>. To support this, generalize the annotations persistence class's single-paragraph read setter (set_read) into a batch API that writes "
   "all items in one transaction (items have para_id, optional read flag, zh_sha/en_sha, or 'restore' of a previous mark) and returns "
   "the previous marks it overwrote; the old single setter delegates to it, the annotations persistence protocol declares it, and the reads "
   "CLI uses the batch API for both mark and unmark."),
  ["marglot/ui_cli.py"]),
 ("I08", "afsim-backend", "5f3ff080", None, "改接口", False,
  ("Declarative tactic pack transitions coerce their priority (int(value or 10)), so 0, booleans, floats such as 1.9, strings, None, "
   "lists and dicts silently become integers. Required: add a shared state-tree validation helper, reusable by other state-tree code, "
   "that rejects any value that is not a real int in 1..100 without coercing it, raising ValueError \"<context> priority must be "
   "integer 1..100, got <value!r>\", and use it when loading declarative pack transitions (default 10 only when the key is absent). The "
   "context names the pack and the transition, e.g. \"Declarative tactic 'fsm-pack-sample' transition 'next'\"."),
  ["backend/src/afsim_mcp/core/tactics/statetree/tactics/loader.py"]),
]

screens = [json.loads(Path(p).read_text(encoding='utf-8')) for p in glob.glob('/tmp/codekeel_m3_eval/screen_results/*.json')]
tasks = []
for tid, repo, commit, tfilter, cat, pilot, prompt, callers in T:
    cands = [s for s in screens if s.get('status') == 'ok' and s['repo'] == repo and s['commit'].startswith(commit)
             and (tfilter is None or any(t.endswith(tfilter) for t in s['tests']))]
    if len(cands) != 1:
        sys.exit(f"{tid}: {len(cands)} screen matches")
    s = cands[0]
    for c in callers:
        assert c in s['gt_files'], (tid, c, s['gt_files'])
    tasks.append({
        "id": tid, "repo": repo, "commit": s['commit'], "parent": s['parent'], "subject": s['subject'],
        "category": cat, "pilot": pilot, "prompt": prompt,
        "test_hint": AF_HINT if repo == "afsim-backend" else MG_HINT,
        "gt_files": s['gt_files'], "test_files": s['tests'], "f2p": s['f2p'],
        "required_callers": callers,
    })
manifest = {
    "schema": "codekeel.m3.tasks.v1",
    "design_ref": "docs/DESIGN_V2.md Section 9",
    "selection": ("Fail-to-pass screening of historical commits (tests pass at C, fail at parent+C tests); ground truth = "
                  "greedy 1-minimal set of non-test files whose change is required for the F2P tests; tasks whose tests "
                  "reference symbols that do not exist at the parent were excluded (no new-name leakage)."),
    "repos": {"afsim-backend": "afsim-mcp Python backend (backend/ + mcp/), cloned --shared --no-checkout",
              "marglot": "yangtaihong59/marglot"},
    "arm2_manifest_budget_bytes": {"afsim-backend": 8192, "marglot": 3072},
    "tasks": tasks,
}
out = sys.argv[1]
with Path(out).open('w', encoding='utf-8') as fh:
    json.dump(manifest, fh, ensure_ascii=False, indent=2)
print(len(tasks), 'tasks;', sum(t['pilot'] for t in tasks), 'pilot;',
      {c: sum(t['category'] == c for t in tasks) for c in ('修缺陷', '加功能', '改接口')},
      {r: sum(t['repo'] == r for t in tasks) for r in ('afsim-backend', 'marglot')})
