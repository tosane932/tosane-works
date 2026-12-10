-- Shared by the source snapshot inspector and the isolated restore inspector.
-- The caller opens a read-only transaction before including this file.
SET LOCAL search_path = pg_catalog;
SET LOCAL TimeZone = 'UTC';
SET LOCAL DateStyle = 'ISO, YMD';
SET LOCAL IntervalStyle = 'iso_8601';
SET LOCAL bytea_output = 'hex';
SET LOCAL extra_float_digits = 3;
SET LOCAL row_security = off;

\if :{?canonical_checks}
\else
\set canonical_checks false
\endif

SELECT json_build_object('kind','revision','value',version_num) FROM public.alembic_version;
SELECT json_build_object('kind','unsupported','count',count(*) +
    (SELECT count(*) FROM pg_largeobject_metadata))
FROM pg_class t JOIN pg_namespace n ON n.oid=t.relnamespace
WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND t.relkind='f';

-- Hash the lossless PostgreSQL record text in a stable order, including duplicates.
-- Blocks bound the size of the innermost string_agg. No row text leaves PostgreSQL.
-- ONLY counts each physical table once, including partitions and inheritance.
SELECT format($table$
    WITH rows AS (
      SELECT encode(sha256(convert_to(t::text,'UTF8')),'hex') COLLATE "C" AS digest
      FROM ONLY %I.%I AS t
    ), ranked AS (
      SELECT digest, (row_number() OVER (ORDER BY digest)-1)/4096 AS block FROM rows
    ), blocks AS (
      SELECT block,count(*) AS rows,
             encode(sha256(convert_to(string_agg(digest,'' ORDER BY digest),'UTF8')),'hex') AS digest
      FROM ranked GROUP BY block
    )
    SELECT json_build_object('kind','table','schema',%L,'name',%L,
      'rows',coalesce(sum(rows),0),
      'sha256',encode(sha256(convert_to(coalesce(string_agg(digest,'' ORDER BY block),''),'UTF8')),'hex'))
    FROM blocks
$table$, n.nspname,t.relname,n.nspname,t.relname)
FROM pg_class t JOIN pg_namespace n ON n.oid=t.relnamespace
WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND t.relkind IN ('r','p')
\gexec

WITH objects(category, identity, definition, invalid) AS (
    SELECT 'column',jsonb_build_array(n.nspname,t.relname,a.attname)::text,
           jsonb_build_array(row_number() OVER (PARTITION BY t.oid ORDER BY a.attnum),
              format_type(a.atttypid,a.atttypmod),a.attnotnull,a.attidentity,a.attgenerated,
              nc.nspname,co.collname,pg_get_expr(d.adbin,d.adrelid))::text, false
    FROM pg_attribute a JOIN pg_class t ON t.oid=a.attrelid
    JOIN pg_namespace n ON n.oid=t.relnamespace
    LEFT JOIN pg_attrdef d ON d.adrelid=t.oid AND d.adnum=a.attnum
    LEFT JOIN pg_collation co ON co.oid=a.attcollation LEFT JOIN pg_namespace nc ON nc.oid=co.collnamespace
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
          AND t.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped
    UNION ALL
    SELECT 'constraint',jsonb_build_array(n.nspname,t.relname,y.typname,c.conname)::text,
           CASE WHEN :canonical_checks AND c.contype='c' THEN (
             -- pg_dump/reparse flattens nested AND/OR and can move a text[]
             -- cast to each unbounded varchar literal. Use PostgreSQL's
             -- precedence-aware rendering, then fold only that literal-array
             -- form back to an explicit text[] cast. Quoted tokens are consumed
             -- whole, so SQL-like text inside them is left intact.
             SELECT string_agg(
               CASE WHEN parts[2] IS NULL THEN parts[1]
                    ELSE 'ARRAY[' || regexp_replace(parts[2],
                         $cast$('(?:[^'\\]|'')*'::character varying)::text$cast$,
                         $replacement$\1$replacement$, 'g') || ']::text[]' END,
               '' ORDER BY ordinal)
             FROM regexp_matches(pg_get_constraintdef(c.oid,true),
               $token$(\mARRAY\[('(?:[^'\\]|'')*'::character varying::text(?:, '(?:[^'\\]|'')*'::character varying::text)*)\]|[Ee]'(?:[^'\\]|\\.|'')*'|'(?:[^']|'')*'|"(?:[^"]|"")*"|.)$token$,
               'gs') WITH ORDINALITY AS tokens(parts, ordinal)
           ) ELSE pg_get_constraintdef(c.oid) END, NOT c.convalidated OR NOT c.conenforced
    FROM pg_constraint c JOIN pg_namespace n ON n.oid=c.connamespace
    LEFT JOIN pg_class t ON t.oid=c.conrelid LEFT JOIN pg_type y ON y.oid=c.contypid
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    UNION ALL
    SELECT 'index',jsonb_build_array(n.nspname,i.relname)::text,pg_get_indexdef(i.oid),
           NOT ix.indisvalid OR NOT ix.indisready OR NOT ix.indislive
    FROM pg_index ix JOIN pg_class i ON i.oid=ix.indexrelid JOIN pg_namespace n ON n.oid=i.relnamespace
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    UNION ALL
    SELECT 'trigger',jsonb_build_array(n.nspname,t.relname,g.tgname)::text,
           jsonb_build_array(pg_get_triggerdef(g.oid),g.tgenabled)::text, false
    FROM pg_trigger g JOIN pg_class t ON t.oid=g.tgrelid JOIN pg_namespace n ON n.oid=t.relnamespace
    WHERE NOT g.tgisinternal AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    UNION ALL
    SELECT 'internal_trigger',jsonb_build_array(n.nspname,t.relname,ct.conname)::text,
           g.tgenabled::text, g.tgenabled NOT IN ('O','A')
    FROM pg_trigger g JOIN pg_class t ON t.oid=g.tgrelid JOIN pg_namespace n ON n.oid=t.relnamespace
    JOIN pg_constraint ct ON g.tgconstraint=ct.oid
    WHERE g.tgisinternal AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    UNION ALL
    SELECT 'sequence',jsonb_build_array(n.nspname,t.relname)::text,
           jsonb_build_array(format_type(s.seqtypid,NULL),s.seqstart,s.seqincrement,s.seqmax,
                 s.seqmin,s.seqcache,s.seqcycle,owner_n.nspname,owner.relname,owner_a.attname)::text,false
    FROM pg_sequence s JOIN pg_class t ON t.oid=s.seqrelid JOIN pg_namespace n ON n.oid=t.relnamespace
    LEFT JOIN pg_depend d ON d.classid='pg_class'::regclass AND d.objid=t.oid
                AND d.refclassid='pg_class'::regclass AND d.deptype IN ('a','i')
    LEFT JOIN pg_class owner ON owner.oid=d.refobjid LEFT JOIN pg_namespace owner_n ON owner_n.oid=owner.relnamespace
    LEFT JOIN pg_attribute owner_a ON owner_a.attrelid=d.refobjid AND owner_a.attnum=d.refobjsubid
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
)
SELECT json_build_object('kind','object','category',category,'count',count(*),
   'invalid',count(*) FILTER (WHERE invalid),'sha256',
   encode(sha256(convert_to(string_agg(jsonb_build_array(identity,definition)::text,'' ORDER BY
                   identity COLLATE "C",definition COLLATE "C"),'UTF8')),'hex'))
FROM objects GROUP BY category;

-- A sequence counter is verified on the isolated DB, but is not part of an MVCC
-- snapshot. Report it separately without calling nextval or comparing live values.
\if :isolated
SELECT format($seq$
   SELECT json_build_object('kind','sequence_state','schema',%L,'name',%L,
            'last_value',last_value,'is_called',is_called) FROM %I.%I
$seq$,n.nspname,t.relname,n.nspname,t.relname)
FROM pg_sequence s JOIN pg_class t ON t.oid=s.seqrelid JOIN pg_namespace n ON n.oid=t.relnamespace
WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
\gexec
\endif

-- Generate orphan checks for all root foreign keys, with native equality operators.
-- MATCH FULL additionally rejects partially-null composite keys.
SELECT json_build_object('kind','unsupported','count',count(*))
FROM pg_constraint c JOIN pg_namespace n ON n.oid=c.connamespace
WHERE c.contype='f' AND (c.conperiod OR c.confmatchtype NOT IN ('s','f'))
      AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema';
SELECT format($fk$
  SELECT json_build_object('kind','orphan','schema',%L,'table',%L,'check',%L,'count',count(*))
  FROM %I.%I c WHERE %s
  (%s AND NOT EXISTS(SELECT FROM %I.%I p WHERE %s))
$fk$, cn.nspname,child.relname,f.conname,cn.nspname,child.relname,
   CASE WHEN f.confmatchtype='f' THEN format('((%s) AND NOT (%s)) OR ',keys.any_present,keys.all_present)
        ELSE '' END,
   keys.all_present,pn.nspname,parent.relname,keys.join_on)
FROM pg_constraint f
JOIN pg_class child ON child.oid=f.conrelid JOIN pg_namespace cn ON cn.oid=child.relnamespace
JOIN pg_class parent ON parent.oid=f.confrelid JOIN pg_namespace pn ON pn.oid=parent.relnamespace
CROSS JOIN LATERAL (
   SELECT string_agg(format('c.%I IS NOT NULL',ca.attname),' AND ') all_present,
          string_agg(format('c.%I IS NOT NULL',ca.attname),' OR ') any_present,
          string_agg(format('p.%I OPERATOR(%I.%s) c.%I',pa.attname,opn.nspname,op.oprname,ca.attname),' AND ') join_on
   FROM unnest(f.conkey,f.confkey,f.conpfeqop) AS key(child_att,parent_att,eq)
   JOIN pg_attribute ca ON ca.attrelid=child.oid AND ca.attnum=key.child_att
   JOIN pg_attribute pa ON pa.attrelid=parent.oid AND pa.attnum=key.parent_att
   JOIN pg_operator op ON op.oid=key.eq JOIN pg_namespace opn ON opn.oid=op.oprnamespace
) keys
WHERE f.contype='f' AND f.conparentid=0 AND NOT f.conperiod AND f.confmatchtype IN ('s','f')
      AND cn.nspname !~ '^pg_' AND cn.nspname <> 'information_schema'
\gexec

-- Preserve the existing Bakery Hub convention even on legacy tables without a declared FK.
SELECT format($dataset$
  SELECT json_build_object('kind','orphan','schema','public','table',%L,'check','dataset_id','count',count(*))
  FROM ONLY public.%I t WHERE t.dataset_id IS NOT NULL
  AND NOT EXISTS(SELECT FROM public.datasets d WHERE d.id=t.dataset_id)
$dataset$,t.relname,t.relname)
FROM pg_attribute a JOIN pg_class t ON t.oid=a.attrelid JOIN pg_namespace n ON n.oid=t.relnamespace
WHERE n.nspname='public' AND t.relkind IN ('r','p') AND t.relname <> 'datasets'
      AND a.attname='dataset_id' AND NOT a.attisdropped
\gexec
