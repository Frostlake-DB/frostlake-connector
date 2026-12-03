"""A high-level client for Frostlake, built on the Frostlake Python driver.

Where the ``frostlake`` driver is a minimal PEP 249 surface, this package adds the
conveniences an application usually wants:

    import frostlake_connector
    conn = frostlake_connector.connect(host="localhost", port=18082, database="MY_DB")
    cur = conn.cursor()
    cur.execute("SELECT id FROM people WHERE id = %s", (1,))
    print(cur.fetchall())

Covered: connect() with a broad keyword surface (unknown keywords are accepted and
ignored), pyformat (%s / %(name)s / %%) and qmark binding, cursors with named
ResultMetadata descriptions / rowcount / query_id, DictCursor, execute_string for
multi-statement scripts, autocommit()/commit()/rollback(), a full errors module, and
role/warehouse/database/schema/session_parameters applied on connect.

Transport is the ``frostlake`` PEP 249 driver (frostlake-python), which must be
importable alongside this package. The engine session is the driver's: close() releases
it, and the setup from connect() goes back on a session that replaces one the engine lost,
unless the lost one held a transaction or context of the caller's (SessionLostError).
"""

import re as _re
import uuid as _uuid
from collections import namedtuple as _namedtuple

import frostlake as _frostlake

from . import constants
from . import errors
from .errors import (  # noqa: F401  (re-exported for `except frostlake_connector.X`)
    DatabaseError,
    DataError,
    Error,
    IntegrityError,
    InterfaceError,
    InternalError,
    NotSupportedError,
    OperationalError,
    ProgrammingError,
    SessionLostError,
)

__version__ = "0.3.2"
apilevel = "2.0"
threadsafety = 2
paramstyle = "pyformat"

ResultMetadata = _namedtuple(
    "ResultMetadata",
    ["name", "type_code", "display_size", "internal_size", "precision", "scale", "is_nullable"],
)


def connect(**kwargs):
    """Open a connection.

    The keywords that matter are host/port (plus database, schema, warehouse, role,
    autocommit, session_parameters, paramstyle, timezone). Anything else — account,
    user, password, authenticator, application, ... — is accepted and ignored, so a
    configuration carried over from another warehouse still loads.
    """
    return FrostlakeConnection(**kwargs)


class FrostlakeConnection(object):
    def __init__(self, **kwargs):
        host = kwargs.get("host") or "localhost"
        port = int(kwargs.get("port") or 18082)
        timeout = kwargs.get("network_timeout") or kwargs.get("socket_timeout") or 300
        self._paramstyle = kwargs.get("paramstyle") or paramstyle
        if self._paramstyle == "format":
            self._paramstyle = "pyformat"
        if self._paramstyle not in ("pyformat", "qmark"):
            raise errors.ProgrammingError(msg="unsupported paramstyle %r" % self._paramstyle)
        self._inner = _frostlake.connect(host=host, port=port, timeout=timeout)
        # The engine only treats statements as transactional after an explicit BEGIN, so
        # autocommit-off is carried here and the BEGIN is issued lazily in _run() — after
        # the USE/ALTER SESSION statements queued below have gone out.
        self._autocommit = bool(kwargs.get("autocommit", True))
        self._inner.autocommit = True
        self._begin_pending = not self._autocommit

        self.role = kwargs.get("role")
        self.warehouse = kwargs.get("warehouse")
        self.database = kwargs.get("database")
        self.schema = kwargs.get("schema")

        # As an account's login does: a role the session cannot take refuses the connection,
        # while a warehouse, database or schema that is missing, or not the role's, is left
        # unset and the connection opens all the same (_use_if_usable).
        scope = []
        if self.role:
            scope.append("USE ROLE " + _quote_ident(self.role))
        if self.warehouse:
            scope.append(_use_if_usable("USE WAREHOUSE " + _quote_ident(self.warehouse)))
        if self.database:
            scope.append(_use_if_usable("USE DATABASE " + _quote_ident(self.database)))
        if self.schema:
            scope.append(_use_if_usable("USE SCHEMA " + _quote_ident(self.schema)))
        session_parameters = dict(kwargs.get("session_parameters") or {})
        if kwargs.get("timezone"):
            session_parameters.setdefault("TIMEZONE", kwargs["timezone"])
        for key, value in session_parameters.items():
            scope.append(
                "ALTER SESSION SET %s = %s" % (_quote_ident(str(key)), _session_value(value))
            )
        # The session is the driver's, so the connection's scope is handed to it: it goes
        # on before the first statement, and back on the fresh session that replaces one
        # the engine has lost. Run as ordinary statements instead, these would count as
        # context set up by the caller, and a lost session would be refused, not replaced.
        self._inner._use_scope(scope)

    # -- public surface ------------------------------------------------------

    @property
    def session_id(self):
        return self._inner._session_id

    def cursor(self, cursor_class=None):
        cls = cursor_class or FrostlakeCursor
        return cls(self)

    def is_closed(self):
        return self._inner._closed

    def close(self):
        self._inner.close()

    def commit(self):
        _guard(self._inner.commit)
        self._transaction_ended()

    def rollback(self):
        _guard(self._inner.rollback)
        self._transaction_ended()

    def autocommit(self, mode):
        """Turn autocommit on or off.

        With it off, statements run in a transaction that commit()/rollback() control;
        turning it back on commits whatever is open. Merely clearing the driver's flag
        would not do it — without a BEGIN the engine commits each statement as it goes,
        and a later rollback() would have nothing to undo.
        """
        wanted = bool(mode)
        if wanted == self._autocommit:
            return
        self._autocommit = wanted
        if wanted:
            try:
                _guard(self._inner.commit)
            finally:
                # Autocommit is on from here, down in the driver too, whatever the COMMIT
                # met: left off there, the next statement would run in a transaction that
                # nobody commits.
                self._inner.autocommit = True
                self._begin_pending = False
        else:
            self._begin_pending = True

    def _transaction_ended(self):
        """With autocommit off the connection stays transactional, so closing one
        transaction arms the next."""
        if not self._autocommit:
            self._inner.autocommit = True
            self._begin_pending = True

    def execute_string(self, sql_text, remove_comments=False, return_cursors=True, cursor_class=None):
        """Execute a semicolon-separated script; returns the per-statement cursors."""
        del remove_comments  # statements pass through verbatim, comments included
        cursors = []
        for statement in _split_statements(sql_text):
            cur = self.cursor(cursor_class)
            cur.execute(statement)
            cursors.append(cur)
        return cursors if return_cursors else []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    # -- internal ------------------------------------------------------------

    def _run(self, sql, query_id=None, num_statements=None):
        # The driver puts the scope on first (see __init__), so a BEGIN below never
        # precedes it. The BEGIN is spent only once it took: a refused scope statement or
        # a failed BEGIN leaves it owed, so the statement tried next still runs inside the
        # transaction autocommit off promises, where a rollback() can reach it.
        if self._begin_pending:
            _guard(self._inner.begin)
            self._begin_pending = False
        return _guard(self._inner._execute, sql, num_statements, query=sql, query_id=query_id)


class FrostlakeCursor(object):
    arraysize = 1

    def __init__(self, connection):
        self.connection = connection
        self.description = None
        self.rowcount = -1
        self.query_id = None
        self.sqlstate = None
        self._rows = []
        self._pos = 0
        self._inner = None

    # -- execution -----------------------------------------------------------

    def execute(self, command, params=None, num_statements=None, **kwargs):
        """Run one statement, or a pack of them.

        `num_statements` is the account's own connector spelling: how many statements this
        call carries, `0` for any number. It travels with the request, outranks the
        session's MULTI_STATEMENT_COUNT for this call alone, and moves no session state.
        """
        del kwargs  # timeout/_bind_stage/... accepted and ignored
        # Stamp the id before running, so a statement that fails is identifiable too.
        self.query_id = _uuid.uuid4().hex
        self.sqlstate = None
        if params is not None:
            if self.connection._paramstyle == "qmark":
                command = _guard(_frostlake._substitute, command, params,
                                 query=command, query_id=self.query_id)
            else:
                command = _bind_pyformat(command, params)
        out = self.connection._run(command, query_id=self.query_id,
                                   num_statements=num_statements)
        self._load(out)
        return self

    def executemany(self, command, seq_of_params):
        total = 0
        for params in seq_of_params:
            self.execute(command, params)
            if self.rowcount > 0:
                total += self.rowcount
        self.rowcount = total
        return self

    # -- fetching ------------------------------------------------------------

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchmany(self, size=None):
        # size=0 means zero rows; only an omitted size falls back to arraysize.
        n = self.arraysize if size is None else size
        out = self._rows[self._pos:self._pos + n]
        self._pos += len(out)
        return out

    def fetchall(self):
        out = self._rows[self._pos:]
        self._pos = len(self._rows)
        return out

    def close(self):
        self._rows = []
        self.description = None
        return True

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    # -- result loading ------------------------------------------------------

    def _load(self, out):
        self._inner = _frostlake.Cursor(self.connection._inner)
        self._inner._load(out)
        self._absorb()

    def nextset(self):
        """Step to the next result set of a multi-statement execute(); None at the end."""
        if self._inner is None or self._inner.nextset() is None:
            return None
        self._absorb()
        return True

    def _absorb(self):
        inner = self._inner
        self.rowcount = inner.rowcount
        self.description = None
        if inner.description is not None:
            self.description = [
                ResultMetadata(
                    name=d[0],
                    type_code=constants.type_code_for(d[1]),
                    # the driver reports the wire's length for text and binary
                    # columns here, and None for every other type
                    display_size=d[2],
                    internal_size=d[3],
                    precision=d[4],
                    scale=d[5],
                    # d[6] is the server's nullability; only assume nullable when it
                    # did not say.
                    is_nullable=True if d[6] is None else bool(d[6]),
                )
                for d in inner.description
            ]
        self._rows = self._shape(inner._rows)
        self._pos = 0

    def _shape(self, rows):
        return rows


class DictCursor(FrostlakeCursor):
    def _shape(self, rows):
        if self.description is None:
            return rows
        names = [d.name for d in self.description]
        return [dict(zip(names, row)) for row in rows]


# -- helpers -----------------------------------------------------------------


def _guard(fn, *args, **context):
    """Run a driver call, translating its PEP 249 exceptions into this package's own
    error classes so callers only ever have one family to catch.

    `query` and `query_id` name the statement that failed, so a caught error says which
    one it was rather than only what went wrong.
    """
    query = context.get("query")
    query_id = context.get("query_id")
    try:
        return fn(*args)
    except _frostlake.ProgrammingError as e:
        message = str(e)
        # A statement of the connection's own scope (USE ROLE, USE DATABASE, ALTER
        # SESSION, ...) names itself when refused: the caller's statement never ran.
        query = getattr(e, "statement", None) or query
        if message.startswith("SQL compilation error"):
            raise errors.ProgrammingError(msg=message, errno=1003, sqlstate="42000",
                                          query=query, query_id=query_id) from e
        raise errors.ProgrammingError(msg=message, query=query, query_id=query_id) from e
    except _frostlake.SessionLostError as e:
        raise errors.SessionLostError(msg=str(e), query=query, query_id=query_id) from e
    except _frostlake.OperationalError as e:
        raise errors.OperationalError(msg=str(e), query=query, query_id=query_id) from e
    except _frostlake.InterfaceError as e:
        raise errors.InterfaceError(msg=str(e), query=query, query_id=query_id) from e
    except _frostlake.Error as e:
        raise errors.DatabaseError(msg=str(e), query=query, query_id=query_id) from e


def _quote_ident(name):
    return _frostlake._quote_ident(name)


def _use_if_usable(statement):
    """A USE that leaves the session where it stands when the engine refuses it.

    It runs inside an anonymous block whose handler takes any refusal, so the statement
    itself always succeeds; it is still part of the connection's scope, and goes back on
    any session that replaces a lost one.
    """
    return "EXECUTE IMMEDIATE " + _frostlake._encode_string(
        "BEGIN " + statement + "; EXCEPTION WHEN OTHER THEN NULL; END;")


def _session_value(value):
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    return _frostlake._encode_string(str(value))


# A name as the lexer reads one, [a-zA-Z_][a-zA-Z0-9_$]*: read whole, so the $$ inside
# a$$b opens no dollar-quoted body.
_NAME_START = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_")
_NAME_PART = _NAME_START | frozenset("0123456789$")
# The schemes of the lexer's FILE_URL, the unquoted URL of a PUT or GET.
_URL_SCHEMES = frozenset(("FILE", "S3", "AZURE", "GCS", "HTTPS", "HTTP"))
_URL_REST = _re.compile(r"[^ \t\r\n',;)]*")
_BACKTICK_NAME = _re.compile(r"`[\x21\x23-\x26\x28-\x5f\x61-\x7e]+`")
_SESSION_VARIABLE = _re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*")
# The lexer's number tokens; the longest match is the token, as in the lexer.
_NUMBER_FORMS = (
    _re.compile(r"[0-9]+"),
    _re.compile(r"[0-9]+\.[0-9]*(?:[eE][+-]?[0-9]+)?"),
    _re.compile(r"[0-9]+[eE][+-]?[0-9]+"),
    _re.compile(r"[0-9]+\.[0-9]+\.[0-9]+"),
    _re.compile(r"0[xX][0-9a-fA-F]+"),
    _re.compile(r"[0-9]+(?:\.[0-9]*)?[eE][+-]?"),
    _re.compile(r"0[xX]"),
    _re.compile(r"[0-9]+\.[0-9]+\."),
)


def _skip_name(sql, i):
    """Index just past the name starting at `i`. A URL scheme followed by :// is the
    lexer's FILE_URL instead, which runs to a blank, a quote, a comma, a semicolon or a
    closing parenthesis: the // inside it starts no comment."""
    j = i + 1
    n = len(sql)
    while j < n and sql[j] in _NAME_PART:
        j += 1
    if sql.startswith("://", j) and sql[i:j].upper() in _URL_SCHEMES:
        return _URL_REST.match(sql, j + 3).end()
    return j


def _skip_number(sql, i):
    """Index just past the number starting at the digit at `i`, read as the lexer reads
    one: 1e5 and 0x1F are one token each, so a $$ right after them opens a body."""
    end = i + 1
    for form in _NUMBER_FORMS:
        found = form.match(sql, i)
        if found is not None and found.end() > end:
            end = found.end()
    return end


def _skip_non_code(sql, i):
    """Index just past the literal, quoted identifier, $$ body, comment, name, number or
    session variable starting at `i`, or -1 when `i` is code."""
    ch = sql[i]
    if ch in _NAME_START:
        return _skip_name(sql, i)
    if "0" <= ch <= "9":
        return _skip_number(sql, i)
    if ch == "'":
        return _frostlake._skip_string(sql, i)
    if ch == '"':
        return _frostlake._skip_quoted(sql, i, '"')
    if ch == "`":
        # A name between backticks is one name; a backtick that opens none is a
        # character of its own.
        found = _BACKTICK_NAME.match(sql, i)
        return -1 if found is None else found.end()
    if sql.startswith("--", i) or sql.startswith("//", i):
        return _frostlake._skip_line(sql, i)
    if sql.startswith("/*", i):
        end = sql.find("*/", i + 2)
        return len(sql) if end < 0 else end + 2
    if sql.startswith("$$", i):
        # A $$…$$ body (procedure/UDF source) is data start to finish.
        return _frostlake._skip_dollar_quoted(sql, i)
    if ch == "$":
        # $v is a session variable, so $v$$…$$ is $v and then a $$ body.
        found = _SESSION_VARIABLE.match(sql, i)
        return -1 if found is None else found.end()
    return -1


def _bind_pyformat(sql, params):
    """Inline %s / %(name)s placeholders (%% escapes a percent), skipping string
    literals, quoted identifiers and comments — same scanner as the driver."""
    named = isinstance(params, dict)
    positional = None if named else list(params)
    out = []
    next_param = 0
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        j = _skip_non_code(sql, i)
        if j >= 0:
            out.append(sql[i:j])
            i = j
        elif ch == "%":
            if sql.startswith("%%", i):
                out.append("%")
                i += 2
            elif sql.startswith("%s", i):
                if named:
                    raise errors.ProgrammingError(msg="%s placeholder with dict parameters")
                if next_param >= len(positional):
                    raise errors.ProgrammingError(msg="not enough parameters for placeholders")
                out.append(_format(positional[next_param]))
                next_param += 1
                i += 2
            elif sql.startswith("%(", i):
                end = sql.find(")s", i + 2)
                if end < 0:
                    raise errors.ProgrammingError(msg="unterminated %(name)s placeholder")
                key = sql[i + 2:end]
                if not named:
                    raise errors.ProgrammingError(msg="%(name)s placeholder with sequence parameters")
                if key not in params:
                    raise errors.ProgrammingError(msg="missing parameter %r" % key)
                out.append(_format(params[key]))
                i = end + 2
            else:
                out.append(ch)
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _format(value):
    return _guard(_frostlake._format_literal, value)


def _split_statements(sql_text):
    """Split a script on top-level semicolons, respecting literals and comments."""
    statements = []
    start = 0
    i = 0
    n = len(sql_text)
    while i < n:
        ch = sql_text[i]
        # Procedure and UDF bodies are full of semicolons; splitting on them would
        # tear a CREATE PROCEDURE into fragments.
        past = _skip_non_code(sql_text, i)
        if past >= 0:
            i = past
        elif ch == ";":
            statement = sql_text[start:i].strip()
            if statement:
                statements.append(statement)
            i += 1
            start = i
        else:
            i += 1
    tail = sql_text[start:].strip()
    if tail:
        statements.append(tail)
    return statements
