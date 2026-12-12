"""Dashboard config schema for the relatedb-memory provider.

Hermes loads this file by path, so it may import only
``plugins.memory.config_schema``. The defaults repeat those in
``relatedb_memory.config``; a test keeps the two in sync.
"""

from plugins.memory.config_schema import (
    KIND_BOOL,
    KIND_NUMBER,
    KIND_SELECT,
    KIND_TEXT,
    STORAGE_PROVIDER,
    ProviderConfigSchema,
    ProviderField,
    ProviderFieldOption,
)

CONFIG_SCHEMA = ProviderConfigSchema(
    name="relatedb-memory",
    label="RelateDB",
    storage=STORAGE_PROVIDER,
    fields=(
        ProviderField(
            key="snapshot_format",
            label="Snapshot format",
            kind=KIND_SELECT,
            default="parquet",
            description="How the store is persisted.",
            options=(
                ProviderFieldOption("parquet", "Parquet directory", "A directory of Parquet files."),
                ProviderFieldOption("json", "JSON directory", "A diffable directory store."),
                ProviderFieldOption("rl", "Single file (rl)", "One memory.rl file."),
            ),
            inline=True,
        ),
        ProviderField(
            key="db_path",
            label="Store path",
            kind=KIND_TEXT,
            description="Relative paths resolve against the profile's HERMES_HOME. Must be a directory for parquet/json or a .rl file for rl.",
            placeholder="<hermes_home>/memory/",
            inline=True,
        ),
        ProviderField(
            key="embedding_model",
            label="Embedding model",
            kind=KIND_TEXT,
            default="BAAI/bge-small-en-v1.5",
            description="fastembed model used for local vector recall (384-dim by default).",
            group="Recall",
        ),
        ProviderField(
            key="prefetch_top_k",
            label="Facts per turn",
            kind=KIND_NUMBER,
            default="8",
            description="Maximum facts injected on turn prefetch.",
            group="Recall",
        ),
        ProviderField(
            key="auto_extract",
            label="Auto-extract facts",
            kind=KIND_BOOL,
            default="true",
            description="Extract facts from turns in the background.",
            group="Recall",
        ),
        ProviderField(
            key="captured_share",
            label="Captured share of recall",
            kind=KIND_NUMBER,
            default="0.5",
            description="Largest share of the facts per turn that captured transcript turns may fill (0 to 1).",
            group="Recall",
        ),
        ProviderField(
            key="observation_share",
            label="Observation share of recall",
            kind=KIND_NUMBER,
            default="0.25",
            description="Largest share of the facts per turn that Dream Mode observations may fill (0 to 1).",
            group="Recall",
        ),
        ProviderField(
            key="dedupe",
            label="Collapse near-duplicates",
            kind=KIND_BOOL,
            default="true",
            description="Flag near-duplicate facts on write and return one hit per duplicate cluster in recall.",
            group="Recall",
        ),
        ProviderField(
            key="dedupe_threshold",
            label="Duplicate threshold",
            kind=KIND_NUMBER,
            default="0.92",
            description="Cosine similarity at or above which two facts count as duplicates (0 to 1).",
            group="Recall",
        ),
        ProviderField(
            key="mirror_builtin_memory",
            label="Mirror USER.md/MEMORY.md",
            kind=KIND_BOOL,
            default="true",
            description=(
                "Mirror writes made with the built-in memory tool (USER.md, MEMORY.md) into the graph: "
                "relatedb's view of what the model chose to remember, with history and relatedb_as_of. "
                "Turn off to avoid a second copy of what Hermes already injects; relatedb then no longer "
                "sees memory-tool writes and relatedb_remember is the only explicit write path. "
                "Facts already mirrored stay until forgotten."
            ),
            group="Recall",
        ),
        ProviderField(
            key="capture_min_chars",
            label="Capture minimum length",
            kind=KIND_NUMBER,
            default="20",
            description="Turns whose user text is shorter than this many characters are not captured. 0 turns the rule off.",
            group="Capture",
        ),
        ProviderField(
            key="capture_ttl_days",
            label="Captured fact lifetime (days)",
            kind=KIND_NUMBER,
            default="30",
            description="Close captured facts older than this many days; history is kept. 0 never closes by age.",
            group="Capture",
        ),
        ProviderField(
            key="capture_close_on_promotion",
            label="Close captured facts Dream promoted",
            kind=KIND_BOOL,
            default="true",
            description="Close a captured fact once Dream has derived a fact from its episode. Needs Dream Mode.",
            group="Capture",
        ),
        ProviderField(
            key="capture_max_open",
            label="Most open captured facts",
            kind=KIND_NUMBER,
            default="2000",
            description="Keep at most this many captured facts open; the oldest are closed first. 0 turns the cap off.",
            group="Capture",
        ),
        ProviderField(
            key="dream",
            label="Dream Mode",
            kind=KIND_BOOL,
            default="false",
            description="Consolidate captured episodes into reviewed facts when Hermes is idle. Off by default; each run calls the model.",
            group="Dream Mode",
        ),
        ProviderField(
            key="dream_interval_hours",
            label="Dream interval (hours)",
            kind=KIND_NUMBER,
            default="24",
            description="Hours between scheduled Dream runs.",
            group="Dream Mode",
        ),
        ProviderField(
            key="dream_min_idle_hours",
            label="Dream minimum idle (hours)",
            kind=KIND_NUMBER,
            default="2",
            description="Hours Hermes must have been idle before a scheduled Dream run starts.",
            group="Dream Mode",
        ),
        ProviderField(
            key="dream_batch_size",
            label="Dream batch size",
            kind=KIND_NUMBER,
            default="50",
            description="Most episodes one Dream run reads; the rest wait for the next run.",
            group="Dream Mode",
        ),
        ProviderField(
            key="dream_fallback",
            label="Dream model fallback",
            kind=KIND_SELECT,
            default="allow",
            description=(
                "What happens when the Dream Mode model fails. Allow lets Hermes fall back to another model, "
                "which then receives the excerpts. Refuse (strict route mode) fails the run instead and "
                "refuses to start when no fallback can be excluded."
            ),
            options=(
                ProviderFieldOption("allow", "Allow fallback", "Hermes may answer with a fallback model (v1 behaviour)."),
                ProviderFieldOption("refuse", "Refuse fallback", "Excerpts reach only the chosen model, or the run fails."),
            ),
            group="Dream Mode",
        ),
        ProviderField(
            key="dream_context_chars",
            label="Dream context size (characters)",
            kind=KIND_NUMBER,
            default="2000",
            description="Most characters of the maintained Dream context per scope; the oldest, least recently recalled entries are dropped first.",
            group="Dream Mode",
        ),
        ProviderField(
            key="dream_patterns",
            label="Pattern inference",
            kind=KIND_BOOL,
            default="false",
            description=(
                "Also look for tendencies that recur across several conversations and recall them as unconfirmed "
                "inferences with their source count. Needs Dream Mode. Off by default; each run makes one more model call."
            ),
            group="Dream Mode",
        ),
        ProviderField(
            key="dream_strict_provenance",
            label="Strict provenance for project decisions",
            kind=KIND_BOOL,
            default="false",
            description=(
                "Store a Dream Mode project decision only when the project the model names matches the project "
                "of the session that recorded its source conversation. Anything else is held back for you to "
                "approve, reassign or reject, and is not recalled until you do. Off by default."
            ),
            group="Dream Mode",
        ),
        ProviderField(
            key="dream_mask_secrets",
            label="Mask secrets sent to the Dream model",
            kind=KIND_BOOL,
            default="true",
            description=(
                "Replace common secret formats (API keys, bearer tokens, private keys, password assignments) with "
                "[MASKED] in the episode text sent to the consolidation model. Stored episodes are unchanged. "
                "On by default; turn off only when the model is fully trusted."
            ),
            group="Dream Mode",
        ),
        ProviderField(
            key="dream_pattern_min_episodes",
            label="Pattern minimum episodes",
            kind=KIND_NUMBER,
            default="3",
            description="Fewest distinct original episodes that must support a pattern. Several observations from one episode, and summaries of the same episodes, count once.",
            group="Dream Mode",
        ),
        ProviderField(
            key="dream_pattern_share",
            label="Pattern share of recall",
            kind=KIND_NUMBER,
            default="0.15",
            description="Largest share of the facts per turn that inferred patterns may fill (0 to 1).",
            group="Dream Mode",
        ),
        ProviderField(
            key="dream_maintenance_observations",
            label="Maintenance: derive observations",
            kind=KIND_BOOL,
            default="true",
            description="Step 1 of the maintenance task (relatedb-dream-maintenance): derive typed observations. Needs Dream Mode.",
            group="Dream Mode",
        ),
        ProviderField(
            key="dream_maintenance_corrections",
            label="Maintenance: correction proposals",
            kind=KIND_BOOL,
            default="true",
            description="Step 2 of the maintenance task: propose facts, corrections and profile entries from new episodes. Needs Dream Mode.",
            group="Dream Mode",
        ),
        ProviderField(
            key="dream_maintenance_apply",
            label="Maintenance: apply with revision checks",
            kind=KIND_BOOL,
            default="true",
            description="Step 3 of the maintenance task: apply proposals that pass the revision check. Needs correction proposals; with it off the task only records what it would apply.",
            group="Dream Mode",
        ),
        ProviderField(
            key="project",
            label="Project scope",
            kind=KIND_TEXT,
            description="The project this profile's sessions belong to. Dream Mode decisions are recalled only in their own project; with no project a session sees no project decisions.",
            placeholder="project-a",
            group="Dream Mode",
        ),
    ),
)
