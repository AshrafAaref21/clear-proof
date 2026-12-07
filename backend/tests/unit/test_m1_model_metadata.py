from sqlalchemy import CheckConstraint, UniqueConstraint, inspect
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import configure_mappers

from app import models
from app.db.base import Base
from app.models.organizations import MembershipRole
from app.models.requirements import (
    Requirement,
    RequirementDocumentType,
    RequirementRevision,
)
from app.models.vendor_contacts import VendorContact
from app.models.vendor_requirement_assignments import VendorRequirementAssignment
from app.models.vendors import Vendor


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
        "documents",
        "document_outbox",
        "document_versions",
        "security_events",
        "idempotency_keys",
        "vendors",
        "vendor_contacts",
        "requirements",
        "requirement_revisions",
        "vendor_requirement_assignments",
    }


def test_tenant_and_global_tables_have_expected_scope_columns() -> None:
    tenant_tables = {
        "documents",
        "document_outbox",
        "document_versions",
        "memberships",
        "invitations",
        "audit_events",
        "idempotency_keys",
        "vendors",
        "vendor_contacts",
        "requirements",
        "requirement_revisions",
        "vendor_requirement_assignments",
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
    assert ("organization_id", "action", "key") in unique_column_sets("idempotency_keys")
    assert ("organization_id", "id") in unique_column_sets("vendors")
    assert ("organization_id", "normalized_name") in unique_column_sets("vendors")
    assert ("organization_id", "id") in unique_column_sets("requirements")
    assert ("organization_id", "normalized_name") in unique_column_sets("requirements")
    assert ("organization_id", "id") in unique_column_sets("requirement_revisions")
    assert (
        "organization_id",
        "requirement_id",
        "revision_number",
    ) in unique_column_sets("requirement_revisions")
    assert (
        "organization_id",
        "requirement_id",
        "id",
    ) in unique_column_sets("requirement_revisions")
    assert ("organization_id", "id") in unique_column_sets("vendor_requirement_assignments")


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


def test_requirement_document_type_catalog_is_system_controlled() -> None:
    assert [document_type.value for document_type in RequirementDocumentType] == [
        "certificate_of_insurance",
        "security_certification",
        "business_license",
        "tax_form",
        "privacy_policy",
        "data_processing_agreement",
        "security_questionnaire",
        "financial_statement",
        "contract",
        "other",
    ]


def test_vendor_and_requirement_relationships_use_tenant_aware_keys() -> None:
    configure_mappers()

    vendor_contact = inspect(VendorContact).relationships["vendor"]
    assert {(local.name, remote.name) for local, remote in vendor_contact.local_remote_pairs} == {
        ("organization_id", "organization_id"),
        ("vendor_id", "id"),
    }
    assert inspect(Vendor).relationships["contacts"].back_populates == "vendor"

    revision_requirement = inspect(RequirementRevision).relationships["requirement"]
    assert {
        (local.name, remote.name) for local, remote in revision_requirement.local_remote_pairs
    } == {("organization_id", "organization_id"), ("requirement_id", "id")}
    assert inspect(Requirement).relationships["revisions"].back_populates == "requirement"

    current_revision = inspect(Requirement).relationships["current_revision"]
    assert current_revision.viewonly
    assert not current_revision.uselist
    assert {(local.name, remote.name) for local, remote in current_revision.local_remote_pairs} == {
        ("organization_id", "organization_id"),
        ("id", "requirement_id"),
        ("current_revision_number", "revision_number"),
    }


def test_assignment_relationships_use_tenant_aware_keys() -> None:
    configure_mappers()

    vendor_relationship = inspect(VendorRequirementAssignment).relationships["vendor"]
    assert {
        (local.name, remote.name) for local, remote in vendor_relationship.local_remote_pairs
    } == {("organization_id", "organization_id"), ("vendor_id", "id")}

    requirement_relationship = inspect(VendorRequirementAssignment).relationships["requirement"]
    assert {
        (local.name, remote.name) for local, remote in requirement_relationship.local_remote_pairs
    } == {("organization_id", "organization_id"), ("requirement_id", "id")}

    revision_relationship = inspect(VendorRequirementAssignment).relationships[
        "requirement_revision"
    ]
    assert {
        (local.name, remote.name) for local, remote in revision_relationship.local_remote_pairs
    } == {
        ("organization_id", "organization_id"),
        ("requirement_id", "requirement_id"),
        ("requirement_revision_id", "id"),
    }
