"""
The SQL guards every tool that touches the database runs under.

A ``connection.execute_wrapper`` is installed for the duration of the call and
looks at EVERY statement before it reaches Postgres — the ORM's, a script's
raw ``cursor.execute``, ``.update()``, ``bulk_create``, a cascade's deletes.
Refused (status "blocked"), with a sentence saying why:

- DDL — CREATE / ALTER / DROP / TRUNCATE / RENAME / COMMENT ON / GRANT /
  REVOKE / VACUUM / REINDEX / CLUSTER, ``SELECT … INTO``, and COPY … PROGRAM.
  Schema changes go through migrations.
- Transaction and session control from a script (BEGIN, COMMIT, ROLLBACK, SET,
  RESET, DO, CALL …): the connector owns the transaction and its timeout.
- A write (INSERT / UPDATE / DELETE / MERGE / COPY FROM) to a table that a
  BlockRule makes read_only or hidden.
- Any statement that so much as names a hidden table.

Tables come from the rule's models: each model's ``db_table`` plus its
auto-created M2M tables, matched quoted or not. Rows written are counted per
table from ``cursor.rowcount`` into the run's effects.

Built-in rules sit under the editable ones and cannot be lifted from a chat:
the connector's own OAuth tables are hidden (they hold credential hashes) and
its audit log and block list are read-only (a script must not be able to edit
the record of what it did, or the rules that bind it).
"""

import logging
import re
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field

from django.db import connection

logger = logging.getLogger(__name__)

READ_ONLY = "read_only"
HIDDEN = "hidden"

BUILTIN_RULES = (
    ("admin_mcp.OAuthClient", HIDDEN, "The connector's OAuth clients."),
    ("admin_mcp.OAuthAuthCode", HIDDEN, "The connector's OAuth codes."),
    ("admin_mcp.OAuthToken", HIDDEN, "The connector's OAuth tokens."),
    ("admin_mcp.Run", READ_ONLY, "The connector's audit log."),
    ("admin_mcp.BlockRule", READ_ONLY, "The connector's block list."),
)

DDL_WORDS = frozenset({
    "create", "alter", "drop", "truncate", "rename", "comment", "grant",
    "revoke", "vacuum", "reindex", "cluster", "security",
})
CONTROL_WORDS = frozenset({
    "begin", "start", "commit", "end", "abort", "prepare", "set", "reset",
    "discard", "do", "call", "execute", "deallocate", "load", "checkpoint",
    "listen", "unlisten", "import",
})
ALLOWED_SET = ("set constraints", "set time zone", "set timezone")
WRITE_FIRST_WORDS = frozenset({"insert", "update", "delete", "merge", "with", "copy"})

_IDENT = r'((?:"(?:[^"]|"")+"|[a-z_][a-z0-9_$]*)(?:\s*\.\s*(?:"(?:[^"]|"")+"|[a-z_][a-z0-9_$]*))*)'
_WRITE_PATTERNS = (
    re.compile(r"\binsert\s+into\s+" + _IDENT),
    re.compile(r"\bupdate\s+(?:only\s+)?" + _IDENT),
    re.compile(r"\bdelete\s+from\s+(?:only\s+)?" + _IDENT),
    re.compile(r"\bmerge\s+into\s+(?:only\s+)?" + _IDENT),
)
# "on conflict do update set", "for update of t", "for update nowait / skip locked"
_NOT_A_TABLE = frozenset({"set", "of", "nowait", "skip"})
_TOKENS = re.compile(r'"((?:[^"]|"")+)"|([a-z_][a-z0-9_$]*)')
_FIRST_WORD = re.compile(r"[\s(]*([a-z]+)")


class Blocked(Exception):
    """A statement the guards refused. The message is for the person."""


# ---------------------------------------------------------------------------
# Rules → tables
# ---------------------------------------------------------------------------


def tables_for_models(models_) -> set:
    tables = set()
    for model in models_:
        tables.add(model._meta.db_table.lower())
        for m2m in model._meta.local_many_to_many:
            through = m2m.remote_field.through
            if through is not None and through._meta.auto_created:
                tables.add(through._meta.db_table.lower())
    return tables


@dataclass
class RuleSet:
    # table → (target, mode)
    tables: dict = field(default_factory=dict)
    # model labels ("app.Model", lower-cased) that are hidden
    hidden_labels: frozenset = frozenset()
    hidden_apps: frozenset = frozenset()
    # [{target, mode, note, builtin}] for the guide's footer
    listing: list = field(default_factory=list)

    @property
    def read_only_tables(self):
        return {t for t, (_, mode) in self.tables.items() if mode == READ_ONLY}

    @property
    def hidden_tables(self):
        return {t for t, (_, mode) in self.tables.items() if mode == HIDDEN}

    def is_hidden_model(self, model) -> bool:
        return (
            model._meta.label_lower in self.hidden_labels
            or model._meta.app_label in self.hidden_apps
        )


def load_rules() -> RuleSet:
    """The built-in rules plus every BlockRule row. One query. A rule whose
    target no longer resolves (a model removed since) is skipped and logged."""
    from apps.admin_mcp.models import BlockRule, resolve_target

    entries = [(t, m, n, True) for t, m, n in BUILTIN_RULES]
    entries += [
        (rule.target, rule.mode, rule.note, False)
        for rule in BlockRule.objects.all().order_by("target")
    ]

    ruleset = RuleSet()
    hidden_labels, hidden_apps = set(), set()
    for target, mode, note, builtin in entries:
        try:
            models_ = resolve_target(target)
        except (LookupError, ValueError):
            logger.warning("admin_mcp | block rule target no longer exists | target=%s", target)
            continue
        for table in tables_for_models(models_):
            current = ruleset.tables.get(table)
            # hidden beats read_only when two rules name one table
            if current is None or (current[1] == READ_ONLY and mode == HIDDEN):
                ruleset.tables[table] = (target, mode)
        if mode == HIDDEN:
            if target.endswith(".*"):
                hidden_apps.add(target[:-2])
            else:
                hidden_labels.update(m._meta.label_lower for m in models_)
        ruleset.listing.append({"target": target, "mode": mode, "note": note, "builtin": builtin})
    ruleset.hidden_labels = frozenset(hidden_labels)
    ruleset.hidden_apps = frozenset(hidden_apps)
    return ruleset


# ---------------------------------------------------------------------------
# Reading SQL
# ---------------------------------------------------------------------------


def skeleton(sql: str) -> str:
    """`sql` lower-cased with string literals emptied ('') and comments
    removed, quoted identifiers kept. What every check reads, so a keyword
    inside a string or a comment never counts."""
    out = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            end = sql.find("\n", i)
            i = n if end == -1 else end
            out.append(" ")
        elif ch == "/" and nxt == "*":
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            out.append(" ")
        elif ch == "'":
            escaped = i > 0 and sql[i - 1] in "eE" and (i < 2 or not (sql[i - 2].isalnum() or sql[i - 2] == "_"))
            j = i + 1
            while j < n:
                if escaped and sql[j] == "\\":
                    j += 2
                    continue
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            out.append("''")
            i = j + 1
        elif ch == "$":
            match = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", sql[i:])
            if match:
                tag = match.group(0)
                end = sql.find(tag, i + len(tag))
                i = n if end == -1 else end + len(tag)
                out.append("''")
            else:
                out.append(ch)
                i += 1
        elif ch == '"':
            j = i + 1
            while j < n:
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    break
                j += 1
            out.append(sql[i:j + 1].lower())
            i = j + 1
        else:
            out.append(ch.lower())
            i += 1
    return "".join(out)


def statements(sql: str) -> list:
    """The skeleton split into its statements (empty ones dropped)."""
    return [part.strip() for part in skeleton(sql).split(";") if part.strip()]


def first_word(statement: str) -> str:
    match = _FIRST_WORD.match(statement)
    return match.group(1) if match else ""


def _table_name(ident: str) -> str:
    last = re.split(r'\s*\.\s*(?=(?:"|[a-z_]))', ident)[-1]
    if last.startswith('"') and last.endswith('"'):
        last = last[1:-1].replace('""', '"')
    return last


def write_targets(statement: str) -> list:
    word = first_word(statement)
    if word not in WRITE_FIRST_WORDS:
        return []
    if word == "copy":
        match = re.match(r"[\s(]*copy\s+" + _IDENT, statement)
        if match and re.search(r"\bfrom\b", statement):
            return [_table_name(match.group(1))]
        return []
    targets = []
    for pattern in _WRITE_PATTERNS:
        for match in pattern.finditer(statement):
            name = _table_name(match.group(1))
            if name not in _NOT_A_TABLE:
                targets.append(name)
    return targets


def named_tables(statement: str) -> set:
    names = set()
    for quoted, bare in _TOKENS.findall(statement):
        names.add(quoted.replace('""', '"') if quoted else bare)
    return names


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------


class Guard:
    """The execute wrapper. ``read_only`` refuses every write (run_query)."""

    def __init__(self, rules: RuleSet, *, read_only: bool = False):
        self.rules = rules
        self.read_only = read_only
        self.writes = Counter()
        self.blocked = []

    def _refuse(self, message):
        self.blocked.append(message)
        raise Blocked(message)

    def check(self, sql: str) -> list:
        """The tables `sql` writes; raises Blocked for anything refused."""
        hidden = self.rules.hidden_tables
        written = []
        for statement in statements(sql):
            word = first_word(statement)
            if word in DDL_WORDS or (word == "select" and re.search(r"\binto\b", statement)):
                self._refuse(f"Blocked: schema changes go through migrations ({word.upper()}).")
            if word == "copy" and re.search(r"\bprogram\b", statement):
                self._refuse("Blocked: COPY … PROGRAM is not allowed.")
            if word == "rollback" and not re.match(r"rollback\s+to\b", statement):
                self._refuse("Blocked: scripts can't manage transactions; the connector commits or rolls back the whole run.")
            if word in CONTROL_WORDS:
                if word == "set" and statement.startswith(ALLOWED_SET):
                    pass
                elif word in ("begin", "start", "commit", "end", "abort", "prepare"):
                    self._refuse("Blocked: scripts can't manage transactions; the connector commits or rolls back the whole run.")
                else:
                    self._refuse(f"Blocked: {word.upper()} is not allowed from the connector.")

            if hidden:
                touched = named_tables(statement) & hidden
                if touched:
                    table = sorted(touched)[0]
                    self._refuse(f"Blocked: {self.rules.tables[table][0]} is hidden from the connector.")

            targets = write_targets(statement)
            if targets and self.read_only:
                self._refuse(f"Blocked: this tool is read-only ({word.upper()}).")
            for table in targets:
                rule = self.rules.tables.get(table)
                if rule is not None:
                    self._refuse(f"Blocked: {rule[0]} is {rule[1].replace('_', '-')} for the connector.")
            written.extend(targets)
        return written

    def __call__(self, execute, sql, params, many, context):
        written = self.check(sql)
        result = execute(sql, params, many, context)
        if written:
            cursor = context.get("cursor")
            rowcount = getattr(cursor, "rowcount", -1)
            self.writes[written[0]] += rowcount if isinstance(rowcount, int) and rowcount > 0 else 0
            for table in written[1:]:
                self.writes[table] += 0
        return result

    def effects(self) -> dict:
        return {table: count for table, count in sorted(self.writes.items())}


@contextmanager
def guarded(guard: Guard):
    """Install `guard` on this thread's connection for the block."""
    with connection.execute_wrapper(guard):
        yield guard


@contextmanager
def guarded_reads(rules: RuleSet | None = None):
    """
    A read tool's own ORM reads, outside the engine, under the same guards,
    read-only: a statement naming a hidden table raises Blocked before it
    reaches Postgres (the tool's answer is then "blocked"), and any write is
    refused. A read_only rule changes nothing here: reads are allowed.

    Wrap only plain ORM reads. run_query / stream_query install their own
    guard after their SET statements, which this one would refuse: never call
    them inside this block.
    """
    guard = Guard(rules if rules is not None else load_rules(), read_only=True)
    with guarded(guard):
        yield guard


def hides_model(rules: RuleSet, model) -> bool:
    """Whether `rules` hide `model`'s own table — exactly what the guard
    refuses to read."""
    return model._meta.db_table.lower() in rules.hidden_tables


def set_statement_timeout(seconds: int):
    """SET LOCAL statement_timeout for the current transaction. Must run
    inside the atomic block and BEFORE the guard is installed (the guard
    refuses SET from user code)."""
    with connection.cursor() as cursor:
        cursor.execute(f"SET LOCAL statement_timeout = {int(seconds) * 1000}")
