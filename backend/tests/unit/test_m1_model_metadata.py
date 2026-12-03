from sqlalchemy import CheckConstraint, UniqueConstraint
from sqlalchemy import Enum as SAEnum

from app import models
from app.db.base import Base
from app.models.organizations import MembershipRole


def test_m1_tables_are_registered_with_alembic_metadata() -> None:
    assert models.User.__tablename__ == "users"
    assert set(Base.metadata.tables) == {
        "users",
        "organizations",
        "memberships",
        "invitations",
        "refresh_tokens",
        "password_reset_tokens",
        "audit_events",
        "security_events",
        "idempotency_keys",
    }


def test_tenant_and_global_tables_have_expected_scope_columns() -> None:
    tenant_tables = {
        "memberships",
        "invitations",
        "audit_events",
        "idempotency_keys",
    }
    global_tables = {
        "users",
        "refresh_tokens",
        "password_reset_tokens",
        "security_events",
    }

    for table_name in tenant_tables:
        assert not Base.metadata.tables[table_name].c.organization_id.nullable

    for table_name in global_tables:
        assert "organization_id" not in Base.metadata.tables[table_name].c

    assert "organization_id" not in Base.metadata.tables["organizations"].c


def test_approved_unique_keys_are_declared() -> None:
    def unique_column_sets(table_name: str) -> set[tuple[str, ...]]:
        table = Base.metadata.tables[table_name]
        return {
            tuple(constraint.columns.keys())
            for constraint in table.constraints
            if isinstance(constraint, UniqueConstraint)
        }

    assert ("email",) in unique_column_sets("users")
    assert ("name",) in unique_column_sets("organizations")
    assert ("domain",) in unique_column_sets("organizations")
    assert ("user_id",) in unique_column_sets("memberships")
    assert ("organization_id", "user_id") in unique_column_sets("memberships")


def test_membership_role_is_a_string_enum_with_database_constraint() -> None:
    membership_table = Base.metadata.tables["memberships"]
    role_type = membership_table.c.role.type

    assert isinstance(role_type, SAEnum)
    assert role_type.enum_class is MembershipRole
    assert role_type.enums == ["admin", "compliance_officer", "read_only"]
    assert any(
        isinstance(constraint, CheckConstraint) and constraint.name == "ck_memberships_role"
        for constraint in membership_table.constraints
    )
