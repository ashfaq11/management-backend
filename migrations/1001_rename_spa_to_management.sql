-- The product is now called "management": rename everything that was called "spa" (tables, columns, indexes,
-- constraints, triggers, sequences, comments, and the bodies of functions) inside this schema.
-- The schema itself is renamed by the migrator (app/migrate.py) before migrations run. Safe to run once; data is untouched.
DO $$
DECLARE
  r record;
  sch text := current_schema();
  pat text := '(?<![A-Za-z])(spas?)(?![a-z])';
  def text;
BEGIN
  -- tables
  FOR r IN SELECT tablename AS n FROM pg_tables WHERE schemaname = sch AND tablename ~ pat LOOP
    EXECUTE format('ALTER TABLE %I RENAME TO %I', r.n, regexp_replace(r.n, pat, CASE WHEN r.n ~ '(?<![A-Za-z])spas(?![a-z])' THEN 'managements' ELSE 'management' END, 'g'));
  END LOOP;
  -- columns
  FOR r IN SELECT c.relname t, a.attname n FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
           JOIN pg_namespace s ON s.oid = c.relnamespace
           WHERE s.nspname = sch AND c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped AND a.attname ~ pat LOOP
    EXECUTE format('ALTER TABLE %I RENAME COLUMN %I TO %I', r.t, r.n, regexp_replace(r.n, pat, CASE WHEN r.n ~ '(?<![A-Za-z])spas(?![a-z])' THEN 'managements' ELSE 'management' END, 'g'));
  END LOOP;
  -- sequences
  FOR r IN SELECT sequencename AS n FROM pg_sequences WHERE schemaname = sch AND sequencename ~ pat LOOP
    EXECUTE format('ALTER SEQUENCE %I RENAME TO %I', r.n, regexp_replace(r.n, pat, CASE WHEN r.n ~ '(?<![A-Za-z])spas(?![a-z])' THEN 'managements' ELSE 'management' END, 'g'));
  END LOOP;
  -- indexes that are not owned by a constraint (those are renamed with the constraint)
  FOR r IN SELECT i.indexname AS n FROM pg_indexes i WHERE i.schemaname = sch AND i.indexname ~ pat
           AND NOT EXISTS (SELECT 1 FROM pg_constraint k JOIN pg_namespace s ON s.oid = k.connamespace WHERE s.nspname = sch AND k.conname = i.indexname) LOOP
    EXECUTE format('ALTER INDEX %I RENAME TO %I', r.n, regexp_replace(r.n, pat, CASE WHEN r.n ~ '(?<![A-Za-z])spas(?![a-z])' THEN 'managements' ELSE 'management' END, 'g'));
  END LOOP;
  -- constraints (primary/unique constraints also rename their index)
  FOR r IN SELECT c.relname t, k.conname n FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
           JOIN pg_namespace s ON s.oid = k.connamespace WHERE s.nspname = sch AND k.conname ~ pat LOOP
    EXECUTE format('ALTER TABLE %I RENAME CONSTRAINT %I TO %I', r.t, r.n, regexp_replace(r.n, pat, CASE WHEN r.n ~ '(?<![A-Za-z])spas(?![a-z])' THEN 'managements' ELSE 'management' END, 'g'));
  END LOOP;
  -- triggers
  FOR r IN SELECT c.relname t, g.tgname n FROM pg_trigger g JOIN pg_class c ON c.oid = g.tgrelid
           JOIN pg_namespace s ON s.oid = c.relnamespace WHERE s.nspname = sch AND NOT g.tgisinternal AND g.tgname ~ pat LOOP
    EXECUTE format('ALTER TRIGGER %I ON %I RENAME TO %I', r.n, r.t, regexp_replace(r.n, pat, CASE WHEN r.n ~ '(?<![A-Za-z])spas(?![a-z])' THEN 'managements' ELSE 'management' END, 'g'));
  END LOOP;
  -- functions: rewrite the body (column and table names inside it changed)
  FOR r IN SELECT p.oid FROM pg_proc p JOIN pg_namespace s ON s.oid = p.pronamespace
           WHERE s.nspname = sch AND p.prokind = 'f' AND p.prosrc ~ pat LOOP
    def := pg_get_functiondef(r.oid);
    def := regexp_replace(def, '(?<![A-Za-z])spas(?![a-z])', 'managements', 'g');
    def := regexp_replace(def, '(?<![A-Za-z])spa(?![a-z])', 'management', 'g');
    EXECUTE def;
  END LOOP;
  -- comments on tables and columns
  FOR r IN SELECT c.relname t, d.objsubid sub, d.description txt,
                  (SELECT a.attname FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attnum = d.objsubid) col
           FROM pg_description d JOIN pg_class c ON c.oid = d.objoid AND d.classoid = 'pg_class'::regclass
           JOIN pg_namespace s ON s.oid = c.relnamespace
           WHERE s.nspname = sch AND c.relkind = 'r' AND d.description ~* '(?<![A-Za-z])spas?(?![a-z])' LOOP
    def := regexp_replace(r.txt, '(?<![A-Za-z])spas(?![a-z])', 'managements', 'gi');
    def := regexp_replace(def, '(?<![A-Za-z])spa(?![a-z])', 'management', 'gi');
    def := replace(replace(def, 'Spa', 'Management'), 'SPA', 'MANAGEMENT');
    IF r.sub = 0 THEN EXECUTE format('COMMENT ON TABLE %I IS %L', r.t, def);
    ELSE EXECUTE format('COMMENT ON COLUMN %I.%I IS %L', r.t, r.col, def); END IF;
  END LOOP;
END $$;

-- Stored request paths in the audit trail follow the renamed routes (/api/spa -> /api/management, /api/spas -> /api/managements).
UPDATE audit_log SET path = regexp_replace(regexp_replace(path, '(?<![A-Za-z])spas(?![a-z])', 'managements', 'g'), '(?<![A-Za-z])spa(?![a-z])', 'management', 'g')
 WHERE path ~ '(?<![A-Za-z])spas?(?![a-z])';
