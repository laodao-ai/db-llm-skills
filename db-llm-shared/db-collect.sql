-- Collect pg_catalog metadata for every non-system PG schema and emit a single-row,
-- single-column JSON text value (collect_version=1). Run via hack/db-collect.sh
-- (psql -At -X -v ON_ERROR_STOP=1 -v schemas_csv='...' -v collect_partitions=false
-- -f hack/db-collect.sql).
--
-- Contract (openspec/changes/db-collect-foundation/design.md Dec-1/Dec-2;
-- requested_schemas):
--   {
--     "collect_version": 1, "collected_at": "...", "database": "...",
--     "requested_schemas": ["a","b"] | null,  -- null = full scan (no --schema/SCHEMAS)
--     "collect_partitions": false,            -- 本次是否采集了分区子表
--     "skipped_partitions": [ { "schema", "table", "count" } ],  -- 见下方「分区子表」
--     "schemas": [ { "schema", "comment", "tables": [...], "views": [...], "functions": [...] } ]
--   }
--
-- 分区子表（pg_class.relispartition 为真的表，含多级分区的中间层）：
--   缺省（collect_partitions=false）不采集。分区可以有几万张，逐张取列会超过
--   60 秒上限，而它们的列结构与父表相同。过滤写在 WHERE 里，被跳过的子表
--   不会执行任何列/注释/索引子查询。顶层分区父表照常采集。
--   skipped_partitions 列出最顶层的分区父表，count 是它的全部后代分区数。
--   父表自身在本次范围内、或有后代分区在本次范围内，就列出；后一种情况让
--   「SCHEMAS 只写了只含分区子表的 schema」时也有提示。
--   collect_partitions=true 时子表照常进 tables[]，skipped_partitions 为 []。
--   这两个键随载荷走，渲染层不再另外接收参数（ADR-0004）。
--
-- Scope per schema:
--   tables   — relkind IN ('r','p','f') (ordinary/partitioned/foreign), each with
--              columns[]/indexes[]/constraints[]/triggers[] and partition_of (parent
--              table name, or null when not a partition). partition_key (DD-8,
--              dbmeta-ddl-files) is pg_get_partkeydef(oid) for partitioned parent
--              tables (relkind='p'), null otherwise (including partition children).
--              options[] (relation-ddl-equivalence T1) is pg_class.reloptions
--              verbatim, same shape as views[].options below; [] for partition
--              parent / foreign tables (PG allows no storage params on them).
--              [relation-ddl-equivalence-r2 T1] options[] additionally merges in
--              this relation's own TOAST relation's reloptions (reltoastrelid),
--              each element prefixed 'toast.', folded into the same sorted set
--              (toast.* storage params live on the toast relation, not the main
--              one, and never carry the prefix there). tablespace
--              (relation-ddl-equivalence T1) is pg_class.reltablespace:
--              null when 0 (database default), else pg_tablespace.spcname.
--              access_method (relation-ddl-equivalence-r2 T1) is pg_am.amname
--              (relam=0 -> null; partition parent tables never carry an explicit
--              AM). foreign (relation-ddl-equivalence-r2 T1) is
--              {server, options[]} for foreign tables (relkind='f') — server is
--              pg_foreign_server.srvname, options[] is pg_foreign_table.ftoptions
--              kept in catalog array order (not sorted, unlike options[] above);
--              null for every non-foreign table. columns[] additionally carry
--              fdw_options (relation-ddl-equivalence-r2 T1) — pg_attribute.
--              attfdwoptions kept in catalog array order; [] for non-FDW columns.
--              indexes[] entries additionally carry tablespace (same expression,
--              applied to the index relation) and options[] (index reloptions,
--              same shape, no toast merge — indexes have no toast relation).
--   views    — relkind IN ('v','m') (view / materialized view), each with
--              columns[] (name/type/nullable/comment/position — no 'default',
--              unlike tables[].columns; dbmeta-knowledge-base D-N). options[]
--              (view-reloptions-ddl T1) is pg_class.reloptions verbatim, one
--              'name=value' string per element, sorted by element text; [] when
--              no options are set (never null, never a missing key).
--              [relation-ddl-equivalence-r2 T1] options[] additionally merges in
--              the view's own TOAST relation's reloptions with the same
--              'toast.'-prefix rule as tables[].options above (materialized
--              views only — ordinary views never have a toast relation).
--              tablespace (relation-ddl-equivalence T1) — same expression as
--              tables[].tablespace. access_method (relation-ddl-equivalence-r2
--              T1) — same expression as tables[].access_method (ordinary views
--              never have an explicit AM -> always null). populated
--              (relation-ddl-equivalence T1) is relispopulated verbatim
--              (always true for ordinary views). indexes[] (relation-ddl-equivalence
--              T1) is the same shape as tables[].indexes minus inherited_from
--              (materialized views can't be partitions); always [] for ordinary
--              views.
--   functions— pg_proc prokind='f' (ordinary functions; no procedures/aggregates in
--              this codebase, see design.md Risks). definition (DD-8,
--              dbmeta-ddl-files) is pg_get_functiondef(oid), the full executable
--              CREATE OR REPLACE FUNCTION shell; source (prosrc, body only) is kept
--              for back-compat/_gaps consumers.
--
-- Schema inclusion rule (Dec-1): a schema is included iff it owns at least one
-- supported, non-extension-owned object among {table/partitioned table/foreign
-- table, view/materialized view, function}. This replaces the old collect.sql
-- rule (relkind IN ('r','p') only), which would miss a schema holding only views
-- or functions. Partition children count as "supported" only when
-- collect_partitions=true, so by default a schema holding nothing but partition
-- children is not included (skipped_partitions still names their parent).
--
-- Extension exclusion (Dec-2): pg_depend rows with deptype='e' mark objects owned
-- by an extension (classid identifies the catalog: pg_class for relations,
-- pg_proc for functions); relations/views/functions/schema-membership all
-- NOT EXISTS against this set.
--
-- Index inherited_from (Dec-1): pg_inherits carries BOTH table-inheritance rows
-- (table oids on both sides) and partition-index-attach rows (index oids on both
-- sides) — MUST filter pg_class.relkind IN ('i','I') on both joined sides, never a
-- bare `inhrelid = <index oid>` join.
--
-- Constraint is_local / contype='n' exclusion (Dec-1): is_local = conislocal AND
-- coninhcount = 0 (a constraint can be locally defined AND inherited at once, per
-- PG docs — conislocal alone is not "not inherited"). PG18 emits contype='n' rows
-- for column NOT NULL — excluded (columns[].nullable already carries this; audit
-- fields are 9x NOT NULL per table and would otherwise flood constraints[]).
--
-- Trigger inherited_from (Dec-1): pg_trigger.tgparentid (nonzero => name of the
-- parent trigger this row was cloned from onto a partition), tgisinternal excluded.
--
-- --schema multi-value filter: hack/db-collect.sh passes a comma-joined list via
-- `-v schemas_csv=...`; empty string means "all schemas" (no filter applied).

WITH RECURSIVE ext_relations AS (
    -- (classid, objid) pairs for objects owned by an extension (Dec-2).
    SELECT d.classid, d.objid
    FROM pg_depend d
    JOIN pg_extension e ON d.refobjid = e.oid AND d.deptype = 'e'
),
-- 只按名字判定的范围。单独成一个 CTE，是因为 skipped_partitions 也要用它：
-- 只含分区子表的 schema 不会进 target_schemas，但仍要给出提示。
scope_schemas AS (
    SELECT n.oid, n.nspname
    FROM pg_namespace n
    WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND n.nspname NOT LIKE 'pg\_%'
      AND (
          :'schemas_csv' = ''
          OR n.nspname = ANY (string_to_array(:'schemas_csv', ','))
      )
),
target_schemas AS (
    SELECT n.oid, n.nspname
    FROM scope_schemas n
    WHERE
      -- Schema inclusion rule (Dec-1): at least one supported, non-extension object.
      EXISTS (
          SELECT 1 FROM pg_class c
          WHERE c.relnamespace = n.oid
            AND c.relkind IN ('r', 'p', 'f', 'v', 'm')
            AND (:'collect_partitions' = 'true' OR NOT c.relispartition)
            AND NOT EXISTS (
                SELECT 1 FROM ext_relations er
                WHERE er.classid = 'pg_class'::regclass AND er.objid = c.oid
            )
          UNION ALL
          SELECT 1 FROM pg_proc p
          WHERE p.pronamespace = n.oid
            AND p.prokind = 'f'
            AND NOT EXISTS (
                SELECT 1 FROM ext_relations er
                WHERE er.classid = 'pg_proc'::regclass AND er.objid = p.oid
            )
      )
),
-- 从最顶层分区父表沿 pg_inherits 一层层往下走，整批连接，不逐张子表查询。
-- 起点只取 relkind='p'，所以普通 INHERITS 表和分区索引都不会混进来：
-- PG 不允许普通继承以分区表为父，分区索引的父是 relkind='I'。
partition_tree AS (
    SELECT c.oid AS root_oid, c.oid AS relid
    FROM pg_class c
    WHERE c.relkind = 'p' AND NOT c.relispartition
    UNION ALL
    SELECT pt.root_oid, i.inhrelid
    FROM partition_tree pt
    JOIN pg_inherits i ON i.inhparent = pt.relid
),
skipped_partitions AS (
    SELECT rn.nspname AS root_schema, r.relname AS root_table, count(*) AS n
    FROM partition_tree pt
    -- relispartition 同时排除起点自身（顶层父表不是分区）。
    JOIN pg_class c ON c.oid = pt.relid AND c.relispartition
    JOIN pg_class r ON r.oid = pt.root_oid
    JOIN pg_namespace rn ON rn.oid = r.relnamespace
    -- 扩展所属的分区无论开关都不采集，不算被跳过。
    WHERE NOT EXISTS (
        SELECT 1 FROM ext_relations er
        WHERE er.classid = 'pg_class'::regclass AND er.objid = c.oid
    )
    GROUP BY r.oid, r.relname, r.relnamespace, rn.nspname
    HAVING r.relnamespace IN (SELECT oid FROM scope_schemas)
        OR bool_or(c.relnamespace IN (SELECT oid FROM scope_schemas))
)
SELECT jsonb_build_object(
    'collect_version', 1,
    'collected_at', now(),
    'database', current_database(),
    'requested_schemas',
        CASE WHEN :'schemas_csv' = '' THEN NULL
             ELSE to_jsonb(string_to_array(:'schemas_csv', ',')) END,
    'collect_partitions', (:'collect_partitions' = 'true'),
    -- CASE 放外层：开启采集时上面的递归 CTE 不会被执行。
    'skipped_partitions',
        CASE WHEN :'collect_partitions' = 'true' THEN '[]'::jsonb
             ELSE COALESCE(
                 (SELECT jsonb_agg(
                      jsonb_build_object(
                          'schema', sp.root_schema, 'table', sp.root_table, 'count', sp.n
                      ) ORDER BY sp.root_schema, sp.root_table)
                  FROM skipped_partitions sp),
                 '[]'::jsonb) END,
    'schemas', COALESCE(
        (SELECT jsonb_agg(schema_obj ORDER BY schema_obj->>'schema') FROM (
            SELECT jsonb_build_object(
                'schema', ts.nspname,
                'comment', obj_description(ts.oid, 'pg_namespace'),
                'tables', (
                    SELECT COALESCE(jsonb_agg(t ORDER BY t->>'name'), '[]'::jsonb)
                    FROM (
                        SELECT jsonb_build_object(
                            'name', c.relname,
                            'kind', CASE c.relkind
                                WHEN 'p' THEN 'partitioned_table'
                                WHEN 'f' THEN 'foreign_table'
                                ELSE 'table'
                            END,
                            'comment', obj_description(c.oid, 'pg_class'),
                            'reltuples', GREATEST(c.reltuples, 0)::bigint,
                            -- [relation-ddl-equivalence T1] pg_class.reloptions verbatim,
                            -- same shape as views[].options (view-reloptions-ddl T1):
                            -- one 'name=value' string per element, sorted by element
                            -- text; [] when no options are set (never null, never a
                            -- missing key). Partition parent / foreign tables have no
                            -- storage parameters, so this is naturally [] for them.
                            -- [relation-ddl-equivalence-r2 T1] options also merges in
                            -- this relation's own TOAST relation's reloptions (each
                            -- element prefixed 'toast.'), since toast.* storage params
                            -- (e.g. toast.autovacuum_enabled) live on the toast
                            -- relation (reltoastrelid), not the main relation, and
                            -- never carry the 'toast.' prefix there (decision-memo C1).
                            -- reltoastrelid=0 (no toast relation) or a toast relation
                            -- with no reloptions both leave this union's second leg
                            -- empty, so the result is unchanged for such rows.
                            'options', (
                                SELECT COALESCE(jsonb_agg(o ORDER BY o), '[]'::jsonb)
                                FROM (
                                    SELECT o FROM unnest(c.reloptions) AS o
                                    UNION ALL
                                    SELECT 'toast.' || o
                                    FROM pg_class tc
                                    CROSS JOIN unnest(tc.reloptions) AS o
                                    WHERE tc.oid = c.reltoastrelid
                                ) AS u
                            ),
                            -- [relation-ddl-equivalence-r2 T1] pg_class.relam ->
                            -- pg_am.amname; relam=0 (partition parent tables, which
                            -- never carry an explicit AM) -> null.
                            'access_method', (SELECT amname FROM pg_am WHERE oid = NULLIF(c.relam, 0)),
                            -- [relation-ddl-equivalence-r2 T1] foreign tables only:
                            -- server name + table-level FDW options (ftoptions),
                            -- kept in catalog array order (pg_dump/user-written order,
                            -- not sorted like reloptions); null for every non-foreign
                            -- table (relkind != 'f').
                            'foreign', (
                                CASE WHEN c.relkind = 'f' THEN (
                                    SELECT jsonb_build_object(
                                        'server', s.srvname,
                                        'options', COALESCE(
                                            (SELECT jsonb_agg(o ORDER BY ord)
                                             FROM unnest(ft.ftoptions) WITH ORDINALITY AS t(o, ord)),
                                            '[]'::jsonb
                                        )
                                    )
                                    FROM pg_foreign_table ft
                                    JOIN pg_foreign_server s ON s.oid = ft.ftserver
                                    WHERE ft.ftrelid = c.oid
                                ) ELSE NULL END
                            ),
                            -- [relation-ddl-equivalence T1] pg_class.reltablespace: 0 means
                            -- the relation uses the database default tablespace, rendered
                            -- as null (no TABLESPACE clause on render, matching pg_dump).
                            'tablespace', (SELECT spcname FROM pg_tablespace WHERE oid = NULLIF(c.reltablespace, 0)),
                            -- DD-8: partition key definition text for partitioned
                            -- parent tables (relkind='p'); null for everything else,
                            -- including partition children themselves.
                            'partition_key', CASE WHEN c.relkind = 'p' THEN pg_get_partkeydef(c.oid) END,
                            -- [impl-review-fix] F1: pg_inherits also carries plain table
                            -- INHERITS rows (not just partition attach rows), and a
                            -- multi-parent INHERITS table would make this scalar subquery
                            -- return >1 row and error the whole collection. Restrict to
                            -- true partitions (c.relispartition) so INHERITS tables get
                            -- partition_of=null instead.
                            'partition_of', (
                                CASE WHEN c.relispartition THEN (
                                    SELECT p.relname
                                    FROM pg_inherits i
                                    JOIN pg_class p
                                        ON p.oid = i.inhparent
                                       AND p.relkind IN ('r', 'p', 'f')
                                    WHERE i.inhrelid = c.oid
                                ) ELSE NULL END
                            ),
                            'columns', (
                                SELECT COALESCE(jsonb_agg(col ORDER BY (col->>'position')::int), '[]'::jsonb)
                                FROM (
                                    SELECT jsonb_build_object(
                                        'position', a.attnum,
                                        'name', a.attname,
                                        'type', format_type(a.atttypid, a.atttypmod),
                                        'default', pg_get_expr(ad.adbin, ad.adrelid),
                                        'nullable', NOT a.attnotnull,
                                        'comment', col_description(c.oid, a.attnum),
                                        -- [relation-ddl-equivalence-r2 T1] pg_attribute.
                                        -- attfdwoptions verbatim, catalog array order
                                        -- (not sorted); [] for every non-FDW column
                                        -- (attfdwoptions is NULL there).
                                        'fdw_options', COALESCE(
                                            (SELECT jsonb_agg(o ORDER BY ord)
                                             FROM unnest(a.attfdwoptions) WITH ORDINALITY AS t(o, ord)),
                                            '[]'::jsonb
                                        )
                                    ) AS col
                                    FROM pg_attribute a
                                    LEFT JOIN pg_attrdef ad
                                        ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
                                    WHERE a.attrelid = c.oid
                                      AND a.attnum > 0
                                      AND NOT a.attisdropped
                                ) cols
                            ),
                            'indexes', (
                                SELECT COALESCE(jsonb_agg(idx ORDER BY idx->>'name'), '[]'::jsonb)
                                FROM (
                                    SELECT jsonb_build_object(
                                        'name', i.relname,
                                        'definition', pg_get_indexdef(i.oid),
                                        'inherited_from', (
                                            SELECT pi.relname
                                            FROM pg_inherits inh
                                            JOIN pg_class pi
                                                ON pi.oid = inh.inhparent
                                               AND pi.relkind IN ('i', 'I')
                                            WHERE inh.inhrelid = i.oid
                                        ),
                                        -- [relation-ddl-equivalence T1] index reltablespace,
                                        -- same expression as tables[].tablespace below,
                                        -- applied to the index relation.
                                        'tablespace', (SELECT spcname FROM pg_tablespace WHERE oid = NULLIF(i.reltablespace, 0)),
                                        -- [relation-ddl-equivalence T1] index reloptions,
                                        -- same shape as tables[].options / views[].options.
                                        'options', (
                                            SELECT COALESCE(jsonb_agg(o ORDER BY o), '[]'::jsonb)
                                            FROM unnest(i.reloptions) AS o
                                        )
                                    ) AS idx
                                    FROM pg_index ix
                                    JOIN pg_class i
                                        ON i.oid = ix.indexrelid
                                       AND i.relkind IN ('i', 'I')
                                    WHERE ix.indrelid = c.oid
                                      -- [T45⑤] skip invalid indexes (failed CREATE INDEX
                                      -- CONCURRENTLY / REINDEX CONCURRENTLY leftovers):
                                      -- they are not usable and must not be replayed as
                                      -- if they were real DDL.
                                      AND ix.indisvalid
                                ) idxs
                            ),
                            'constraints', (
                                SELECT COALESCE(jsonb_agg(con ORDER BY con->>'name'), '[]'::jsonb)
                                FROM (
                                    SELECT jsonb_build_object(
                                        'name', k.conname,
                                        'type', k.contype,
                                        'definition', pg_get_constraintdef(k.oid),
                                        'is_local', (k.conislocal AND k.coninhcount = 0)
                                    ) AS con
                                    FROM pg_constraint k
                                    WHERE k.conrelid = c.oid
                                      AND k.contype != 'n'
                                      -- 外键指向分区表时，PG 在引用表上为每个分区各建
                                      -- 一条克隆约束（父约束在同一张表上）。重放原约束
                                      -- 会自动带出它们，列出来只会重复并指向没采集的子表。
                                      -- 分区子表从父表继承的约束，父约束在另一张表上，保留。
                                      AND NOT EXISTS (
                                          SELECT 1 FROM pg_constraint pk
                                          WHERE pk.oid = k.conparentid
                                            AND pk.conrelid = k.conrelid
                                      )
                                ) cons
                            ),
                            'triggers', (
                                SELECT COALESCE(jsonb_agg(trg ORDER BY trg->>'name'), '[]'::jsonb)
                                FROM (
                                    SELECT jsonb_build_object(
                                        'name', tg.tgname,
                                        'definition', pg_get_triggerdef(tg.oid),
                                        'enabled', tg.tgenabled,
                                        'inherited_from', (
                                            SELECT ptg.tgname
                                            FROM pg_trigger ptg
                                            WHERE ptg.oid = tg.tgparentid
                                        )
                                    ) AS trg
                                    FROM pg_trigger tg
                                    WHERE tg.tgrelid = c.oid
                                      AND NOT tg.tgisinternal
                                ) trgs
                            )
                        ) AS t
                        FROM pg_class c
                        WHERE c.relnamespace = ts.oid
                          AND c.relkind IN ('r', 'p', 'f')
                          AND (:'collect_partitions' = 'true' OR NOT c.relispartition)
                          AND NOT EXISTS (
                              SELECT 1 FROM ext_relations er
                              WHERE er.classid = 'pg_class'::regclass AND er.objid = c.oid
                          )
                    ) tables
                ),
                'views', (
                    SELECT COALESCE(jsonb_agg(v ORDER BY v->>'name'), '[]'::jsonb)
                    FROM (
                        SELECT jsonb_build_object(
                            'name', c.relname,
                            'kind', CASE c.relkind WHEN 'm' THEN 'materialized_view' ELSE 'view' END,
                            'comment', obj_description(c.oid, 'pg_class'),
                            'definition', pg_get_viewdef(c.oid, true),
                            -- [spec-review-amendment] D-N (Q1 拍板 A): view columns, same shape
                            -- as tables[].columns minus 'default' (views don't carry
                            -- pg_attrdef-level column defaults the way base tables do).
                            'columns', (
                                SELECT COALESCE(jsonb_agg(col ORDER BY (col->>'position')::int), '[]'::jsonb)
                                FROM (
                                    SELECT jsonb_build_object(
                                        'position', a.attnum,
                                        'name', a.attname,
                                        'type', format_type(a.atttypid, a.atttypmod),
                                        'nullable', NOT a.attnotnull,
                                        'comment', col_description(c.oid, a.attnum)
                                    ) AS col
                                    FROM pg_attribute a
                                    WHERE a.attrelid = c.oid
                                      AND a.attnum > 0
                                      AND NOT a.attisdropped
                                ) cols
                            ),
                            -- [view-reloptions-ddl T1] pg_class.reloptions verbatim,
                            -- one string per element ('name=value'), sorted by element
                            -- text; zero options -> jsonb_agg NULL -> COALESCE '[]'.
                            -- [relation-ddl-equivalence-r2 T1] same toast-merge as
                            -- tables[].options above -- a materialized view's own
                            -- toast relation's reloptions, 'toast.'-prefixed, folded
                            -- into the same sorted set (decision-memo C1: ordinary
                            -- views never have a toast relation, so this is a no-op
                            -- for kind='view').
                            'options', (
                                SELECT COALESCE(jsonb_agg(o ORDER BY o), '[]'::jsonb)
                                FROM (
                                    SELECT o FROM unnest(c.reloptions) AS o
                                    UNION ALL
                                    SELECT 'toast.' || o
                                    FROM pg_class tc
                                    CROSS JOIN unnest(tc.reloptions) AS o
                                    WHERE tc.oid = c.reltoastrelid
                                ) AS u
                            ),
                            -- [relation-ddl-equivalence-r2 T1] same expression as
                            -- tables[].access_method above; relam=0 (ordinary views
                            -- never have an explicit AM) -> null.
                            'access_method', (SELECT amname FROM pg_am WHERE oid = NULLIF(c.relam, 0)),
                            -- [relation-ddl-equivalence T1] relispopulated verbatim; always
                            -- true for ordinary views (kind='view'), meaningful only for
                            -- materialized views.
                            'populated', c.relispopulated,
                            -- [relation-ddl-equivalence T1] same expression as
                            -- tables[].tablespace above, applied to the view relation.
                            'tablespace', (SELECT spcname FROM pg_tablespace WHERE oid = NULLIF(c.reltablespace, 0)),
                            -- [relation-ddl-equivalence T1] same shape as tables[].indexes,
                            -- minus 'inherited_from' (materialized views can't be
                            -- partitions); ordinary views always []. Materialized views
                            -- can't hold constraints, so no p/u/x skip logic is needed.
                            'indexes', (
                                SELECT COALESCE(jsonb_agg(idx ORDER BY idx->>'name'), '[]'::jsonb)
                                FROM (
                                    SELECT jsonb_build_object(
                                        'name', i.relname,
                                        'definition', pg_get_indexdef(i.oid),
                                        'options', (
                                            SELECT COALESCE(jsonb_agg(o ORDER BY o), '[]'::jsonb)
                                            FROM unnest(i.reloptions) AS o
                                        ),
                                        'tablespace', (SELECT spcname FROM pg_tablespace WHERE oid = NULLIF(i.reltablespace, 0))
                                    ) AS idx
                                    FROM pg_index ix
                                    JOIN pg_class i
                                        ON i.oid = ix.indexrelid
                                       AND i.relkind IN ('i', 'I')
                                    WHERE ix.indrelid = c.oid
                                      -- [T45⑤] same invalid-index filter as tables[].indexes.
                                      AND ix.indisvalid
                                ) idxs
                            )
                        ) AS v
                        FROM pg_class c
                        WHERE c.relnamespace = ts.oid
                          AND c.relkind IN ('v', 'm')
                          AND NOT EXISTS (
                              SELECT 1 FROM ext_relations er
                              WHERE er.classid = 'pg_class'::regclass AND er.objid = c.oid
                          )
                    ) views
                ),
                'functions', (
                    SELECT COALESCE(jsonb_agg(f ORDER BY f->>'name'), '[]'::jsonb)
                    FROM (
                        SELECT jsonb_build_object(
                            'name', p.proname,
                            'identity_args', pg_get_function_identity_arguments(p.oid),
                            'arg_names', COALESCE(to_jsonb(p.proargnames), '[]'::jsonb),
                            'result_type', pg_get_function_result(p.oid),
                            'language', l.lanname,
                            'comment', obj_description(p.oid, 'pg_proc'),
                            'source', p.prosrc,
                            -- DD-8: full executable function shell (CREATE OR REPLACE
                            -- FUNCTION ... $function$...$function$), source kept above
                            -- for _gaps/back-compat consumers that only want the body.
                            'definition', pg_get_functiondef(p.oid)
                        ) AS f
                        FROM pg_proc p
                        JOIN pg_language l ON l.oid = p.prolang
                        WHERE p.pronamespace = ts.oid
                          AND p.prokind = 'f'
                          AND NOT EXISTS (
                              SELECT 1 FROM ext_relations er
                              WHERE er.classid = 'pg_proc'::regclass AND er.objid = p.oid
                          )
                    ) funcs
                )
            ) AS schema_obj
            FROM target_schemas ts
        ) schemas_wrap),
        '[]'::jsonb
    )
)::text;
