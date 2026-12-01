"""Postgres row-level security (defense-in-depth).

Every tenant table is scoped to the request's company via the
``app.current_company`` GUC. Even a query that forgets ``WHERE company_id = ?``
then returns only the current company's rows (or none if the GUC is unset —
fail closed).

No-op on non-Postgres engines (e.g. SQLite in tests), where the
application-level ``company_id`` filters remain the enforcement.
"""

from contextvars import ContextVar

from sqlalchemy import event
from sqlmodel import Session as SQLModel_Session

RLS_SETTING = "app.current_company"

# Where the request's company lives on its Session. The Session is the one thing the authorization dependency and
# the route share for the whole request (FastAPI caches it), so it is what a later transaction of the same request
# can still read.
SESSION_COMPANY = "rls_company"

# The scope of a transaction nobody has given a company yet. No company has this id, so every policy matches no
# rows: the same as an unset GUC, but safe on a pooled connection (see _scope_new_transaction).
NO_COMPANY = -1

# Company for code that opens a transaction outside a request. NOT how a request carries it: FastAPI runs a sync
# dependency in a threadpool worker with a *copy* of the context, so what the authorization dependency sets here
# never reaches the route.
_current_company: ContextVar[int | None] = ContextVar("current_company", default=None)


def set_current_company(company_id: int | None) -> None:
    _current_company.set(company_id)


def clear_current_company() -> None:
    _current_company.set(None)


def _set_guc(connection, company_id: int) -> None:
    # Session-scoped (is_local=false): it stays on the connection for the rest of the transaction and past its
    # commit. It does not outlive a rollback (that undoes it), and the next transaction may be on another pooled
    # connection: _scope_new_transaction sets it again on every one.
    connection.exec_driver_sql(
        "SELECT set_config(%s, %s, false)", (RLS_SETTING, str(company_id))
    )


def apply_company_to_session(session: SQLModel_Session, company_id: int) -> None:
    """Scope the session to the company: its transaction in flight and every one it opens after.

    Called right after the API key resolves the company, so the in-flight
    transaction (which already read api_key) is scoped for the rest of the request.
    Guards on the session's own bind, so it works even if the global engine differs.
    """
    session.info[SESSION_COMPANY] = company_id
    bind = session.get_bind()
    if bind.dialect.name != "postgresql":
        return
    _set_guc(session.connection(), company_id)


@event.listens_for(SQLModel_Session, "after_begin")
def _scope_new_transaction(session, transaction, connection) -> None:
    """Every transaction starts scoped: to the session's company, or to no company at all.

    A route that commits and then reads again (a refresh, an expired attribute) opens a new transaction, and the
    pool may hand it a different connection. That connection still carries what its last request left in the GUC:
    another company's id if that request committed, or '' if it rolled back (a rolled-back set_config reads back
    as an empty string, not NULL, and ''::int makes every policy raise instead of matching nothing). So the GUC is
    never trusted as found: it is written at the start of every transaction.
    """
    if connection.dialect.name != "postgresql":
        return
    company_id = session.info.get(SESSION_COMPANY)
    if company_id is None:
        company_id = _current_company.get()
    _set_guc(connection, NO_COMPANY if company_id is None else company_id)
