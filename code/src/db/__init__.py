"""Database package for SmartInvoice AI."""

from .database import (
    append_audit_log,
    check_duplicate_invoice,
    create_batch_job,
    get_batch_job,
    get_case,
    get_connection,
    init_db,
    list_cases,
    next_payment_request_id,
    record_prior_invoice,
    save_case,
    update_batch_job,
    verify_audit_chain,
)

__all__ = [
    "append_audit_log",
    "check_duplicate_invoice",
    "create_batch_job",
    "get_batch_job",
    "get_case",
    "get_connection",
    "init_db",
    "list_cases",
    "next_payment_request_id",
    "record_prior_invoice",
    "save_case",
    "update_batch_job",
    "verify_audit_chain",
]
