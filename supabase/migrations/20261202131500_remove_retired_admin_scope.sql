-- Remove the retired top-level "admin" entry from api_keys_new.scope_permissions.
--
-- Keys created by older versions were given
-- {"read": ["*"], "write": ["*"], "admin": ["*"]} by default. The application
-- does not read the "admin" entry: admin routes need an elevated account plus
-- a sign-in credential or the explicit "admin_api" scope
-- (src/services/key_scopes.py). This removes the unused entry from stored rows
-- so the data matches what the application honours; the application no longer
-- writes it either (without_retired_scopes).
--
-- What changes:
--   * rows whose scope_permissions is a JSON object with a top-level "admin"
--     key lose that key; every other entry ("read", "write", ...) is kept.
-- What does not change:
--   * rows whose value is a JSON array (e.g. ["chat","models","images"]),
--     a scalar or NULL;
--   * rows that carry the "admin_api" scope, stored as a top-level
--     "admin_api" key of the object: they are skipped entirely;
--   * no key is added, and nothing but scope_permissions is written (the
--     table's BEFORE UPDATE trigger refreshes updated_at on the changed rows).
--   * the column DEFAULT is '{}' in the migration chain and is left alone; if
--     a database has a DEFAULT object with a top-level "admin" key, that key is
--     removed from the DEFAULT.
--
-- Works whether the column is jsonb (the migration chain) or json. One UPDATE
-- taking row locks only; ALTER ... SET DEFAULT runs only when the DEFAULT needs
-- fixing. Idempotent: a second run matches no rows.
--
-- Down: none needed (the removed entry was not read by anything).

DO $$
DECLARE
    col_type text;
    default_expr text;
    default_value jsonb;
    changed bigint;
BEGIN
    SELECT format_type(a.atttypid, a.atttypmod), pg_get_expr(d.adbin, d.adrelid)
      INTO col_type, default_expr
    FROM pg_attribute a
    LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
    WHERE a.attrelid = 'public.api_keys_new'::regclass
      AND a.attname = 'scope_permissions'
      AND NOT a.attisdropped;

    IF col_type IS NULL OR col_type NOT IN ('json', 'jsonb') THEN
        RAISE EXCEPTION
            'api_keys_new.scope_permissions is %, expected json or jsonb',
            coalesce(col_type, 'missing');
    END IF;

    -- 1) Stored rows. The ::jsonb casts are no-ops on a jsonb column.
    EXECUTE format(
        $sql$
        UPDATE public.api_keys_new
           SET scope_permissions = ((scope_permissions::jsonb) - 'admin')::%s
         WHERE scope_permissions IS NOT NULL
           AND jsonb_typeof(scope_permissions::jsonb) = 'object'
           AND (scope_permissions::jsonb) ? 'admin'
           AND NOT ((scope_permissions::jsonb) ? 'admin_api')
        $sql$,
        col_type
    );
    GET DIAGNOSTICS changed = ROW_COUNT;
    RAISE NOTICE 'remove_retired_admin_scope: % api_keys_new rows updated', changed;

    -- 2) Column DEFAULT, only if it is an object with a top-level "admin" key.
    IF default_expr IS NOT NULL THEN
        BEGIN
            EXECUTE format('SELECT (%s)::jsonb', default_expr) INTO default_value;
        EXCEPTION WHEN OTHERS THEN
            default_value := NULL;  -- not a JSON constant: leave it alone
        END;
        IF default_value IS NOT NULL
           AND jsonb_typeof(default_value) = 'object'
           AND default_value ? 'admin' THEN
            EXECUTE format(
                'ALTER TABLE public.api_keys_new ALTER COLUMN scope_permissions SET DEFAULT %L::%s',
                (default_value - 'admin')::text,
                col_type
            );
            RAISE NOTICE 'remove_retired_admin_scope: column DEFAULT updated';
        END IF;
    END IF;
END $$;
