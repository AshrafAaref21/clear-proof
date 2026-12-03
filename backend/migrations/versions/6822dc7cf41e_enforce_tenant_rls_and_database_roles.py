"""enforce tenant RLS and database roles

Revision ID: 6822dc7cf41e
Revises: 4cd743f50cd6
Create Date: 2026-12-02 14:12:07.610000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.core.config import get_settings

revision: str = "6822dc7cf41e"
down_revision: str | Sequence[str] | None = "4cd743f50cd6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _role_exists(role_name: str) -> bool:
    result = op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :role_name)"),
        {"role_name": role_name},
    )
    return bool(result)


def _create_login_role(role_name: str, password: str) -> None:
    connection = op.get_bind()
    password_literal = connection.scalar(
        sa.text("SELECT quote_literal(:password)"), {"password": password}
    )
    action = "ALTER ROLE" if _role_exists(role_name) else "CREATE ROLE"
    connection.exec_driver_sql(
        f"{action} {role_name} WITH LOGIN NOSUPERUSER NOCREATEDB "
        f"NOCREATEROLE NOBYPASSRLS PASSWORD {password_literal}"
    )


def _create_group_role(role_name: str) -> None:
    if not _role_exists(role_name):
        op.get_bind().exec_driver_sql(
            f"CREATE ROLE {role_name} WITH NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
        )


def _enable_tenant_rls(table_name: str, column_name: str, roles: str) -> None:
    tenant_condition = f"{column_name} = nullif(current_setting('app.org_id', true), '')::uuid"
    op.execute(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {table_name}_tenant_scope ON {table_name} "
        f"FOR ALL TO {roles} USING ({tenant_condition}) "
        f"WITH CHECK ({tenant_condition})"
    )


def upgrade() -> None:
    settings = get_settings()
    _create_login_role("clearproof_app", settings.app_db_password.get_secret_value())
    _create_login_role(
        "clearproof_provisioner", settings.provisioner_db_password.get_secret_value()
    )
    _create_group_role("clearproof_audit_writer")

    op.execute("GRANT clearproof_audit_writer TO clearproof_app")
    op.execute("GRANT USAGE ON SCHEMA public TO clearproof_app, clearproof_provisioner")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE ON users, refresh_tokens, password_reset_tokens "
        "TO clearproof_app"
    )
    op.execute("GRANT SELECT, UPDATE ON organizations TO clearproof_app")
    op.execute("GRANT SELECT, INSERT, UPDATE ON memberships, invitations TO clearproof_app")
    op.execute("GRANT SELECT, INSERT ON audit_events TO clearproof_audit_writer")
    op.execute("GRANT SELECT (id, email) ON users TO clearproof_provisioner")
    op.execute("GRANT SELECT, INSERT ON organizations, memberships TO clearproof_provisioner")

    _enable_tenant_rls("organizations", "id", "clearproof_app, clearproof_provisioner")
    _enable_tenant_rls("memberships", "organization_id", "clearproof_app, clearproof_provisioner")
    _enable_tenant_rls("invitations", "organization_id", "clearproof_app")
    _enable_tenant_rls("audit_events", "organization_id", "clearproof_app")

    op.execute("""
        CREATE FUNCTION clearproof_reject_audit_mutation() RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'audit_events are append-only'
                USING ERRCODE = '42501';
        END;
        $$
        """)
    op.execute("""
        CREATE TRIGGER audit_events_append_only
        BEFORE UPDATE OR DELETE ON audit_events
        FOR EACH ROW EXECUTE FUNCTION clearproof_reject_audit_mutation()
        """)


def downgrade() -> None:
    op.execute("DROP TRIGGER audit_events_append_only ON audit_events")
    op.execute("DROP FUNCTION clearproof_reject_audit_mutation()")

    for table_name in ("organizations", "memberships", "invitations", "audit_events"):
        op.execute(f"DROP POLICY {table_name}_tenant_scope ON {table_name}")
        op.execute(f"ALTER TABLE {table_name} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table_name} DISABLE ROW LEVEL SECURITY")

    op.execute("REVOKE clearproof_audit_writer FROM clearproof_app")
    op.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM clearproof_app")
    op.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM clearproof_provisioner")
    op.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM clearproof_audit_writer")
    op.execute("REVOKE USAGE ON SCHEMA public FROM clearproof_app, clearproof_provisioner")
    op.execute("DROP ROLE clearproof_app")
    op.execute("DROP ROLE clearproof_provisioner")
    op.execute("DROP ROLE clearproof_audit_writer")
