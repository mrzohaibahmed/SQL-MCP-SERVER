-- =====================================================================================
-- Read-only Oracle user for the Claude MCP server (for the DBA)
--
-- Creates:
--   1. a profile that limits what one call and one user can consume, so a heavy query
--      from Claude cannot slow down the ERP;
--   2. the user CLAUDE_RO, which can log in and read, and nothing else;
--   3. SELECT grants on the ERP tables and views Claude may read.
--
-- Before running, replace:
--   APP_OWNER                     the schema (owner) of the ERP tables
--   Use-A-Long-Random-Passw0rd    a long random password (store it safely)
-- and review the limits and the list of tables (step 3).
--
-- Run as a DBA (SYSTEM or a user with CREATE USER / CREATE PROFILE / GRANT ANY OBJECT
-- PRIVILEGE). On a multitenant database, connect to the PDB that holds the ERP.
-- Test it on a test copy of the ERP first.
-- =====================================================================================

-- -------------------------------------------------------------------------------------
-- 1. Resource limits
--    CPU_PER_CALL is in hundredths of a second: 3000 = 30 seconds of CPU per call.
--    LOGICAL_READS_PER_CALL caps the blocks one call may read (1,000,000 is about 8 GB
--    with 8 KB blocks). A query over a limit fails with ORA-02393 / ORA-02395, and
--    Claude is told to narrow it.
--    SESSIONS_PER_USER: the MCP server normally uses 1-5 sessions.
--    PASSWORD_LIFE_TIME UNLIMITED: an expired password would silently stop the server.
--    If your policy requires rotation, set a lifetime and plan to update .env.
-- -------------------------------------------------------------------------------------
CREATE PROFILE claude_ro_profile LIMIT
  SESSIONS_PER_USER          5
  CPU_PER_CALL               3000
  LOGICAL_READS_PER_CALL     1000000
  CONNECT_TIME               UNLIMITED
  IDLE_TIME                  30
  FAILED_LOGIN_ATTEMPTS      10
  PASSWORD_LIFE_TIME         UNLIMITED;

-- Kernel limits (CPU / reads / sessions) are only enforced when RESOURCE_LIMIT is TRUE
-- (the default since 12.1.0.2). Check with:  SHOW PARAMETER resource_limit
-- ALTER SYSTEM SET resource_limit = TRUE SCOPE = BOTH;

-- -------------------------------------------------------------------------------------
-- 2. The user: may log in, nothing else (no roles, no system privileges)
-- -------------------------------------------------------------------------------------
CREATE USER claude_ro IDENTIFIED BY "Use-A-Long-Random-Passw0rd"
  PROFILE claude_ro_profile
  DEFAULT TABLESPACE users
  QUOTA 0 ON users;

GRANT CREATE SESSION TO claude_ro;

-- -------------------------------------------------------------------------------------
-- 3. Read access to the ERP tables and views
--    Option A (recommended): only the tables Claude needs, one line each.
-- -------------------------------------------------------------------------------------
-- GRANT SELECT ON app_owner.customers   TO claude_ro;
-- GRANT SELECT ON app_owner.orders      TO claude_ro;
-- GRANT SELECT ON app_owner.order_lines TO claude_ro;
-- GRANT SELECT ON app_owner.items       TO claude_ro;

--    Option B: every table and view of the schema, except names that look sensitive.
--    Review the exclusion list for your ERP (payroll, salaries, bank accounts,
--    passwords, personal data) before running it.
/*
BEGIN
  FOR t IN (
    SELECT object_name FROM all_objects
     WHERE owner = 'APP_OWNER'
       AND object_type IN ('TABLE', 'VIEW')
       AND object_name NOT LIKE 'BIN$%'
       AND NOT REGEXP_LIKE(object_name,
             'PAY|SALAR|WAGE|BANK|IBAN|CARD|PASSW|PWD|SECRET|TOKEN|SSN|CNIC|AUDIT')
  ) LOOP
    EXECUTE IMMEDIATE 'GRANT SELECT ON "APP_OWNER"."' || t.object_name || '" TO claude_ro';
  END LOOP;
END;
/
*/

-- Do NOT grant: SELECT ANY TABLE, SELECT ANY DICTIONARY, EXECUTE on any package,
-- or any role (CONNECT, RESOURCE, DBA, ...).

-- -------------------------------------------------------------------------------------
-- 4. Check
-- -------------------------------------------------------------------------------------
-- Privileges of the new user (expect only CREATE SESSION):
SELECT privilege FROM dba_sys_privs WHERE grantee = 'CLAUDE_RO';
-- Roles (expect none):
SELECT granted_role FROM dba_role_privs WHERE grantee = 'CLAUDE_RO';
-- Table grants (expect only SELECT):
SELECT owner, table_name, privilege FROM dba_tab_privs WHERE grantee = 'CLAUDE_RO'
 ORDER BY owner, table_name;

-- Then give the MCP server administrator:
--   user CLAUDE_RO, its password, the host, port (1521) and service name of the ERP
--   database, and the schema name (APP_OWNER) for ORACLE_SCHEMA.

-- To remove everything later:
--   DROP USER claude_ro CASCADE;
--   DROP PROFILE claude_ro_profile;
