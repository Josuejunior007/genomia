"""Aplicação controlada de mudanças aprovadas no banco analisado.

Regras de segurança:

* Só executa ``CREATE INDEX`` e ``COMMENT ON`` gerados pelo **servidor**.
* Nunca executa o SQL candidato produzido pela IA; ele é apenas informativo.
* Exige sugestão ``approved``, persona ``desenvolvedor``/``administrador`` e
  ``DB_WRITE_ENABLED=true`` com ``WRITE_DATABASE_URL`` configurada.
* Valida tabela e coluna contra o snapshot atual antes de executar.
* Registra cada tentativa em ``apply_logs`` (sucesso ou falha).
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.audit import ApplyLog
from app.models.suggestion import Suggestion
from app.schemas.schema import ApplyPreview, ApplyResponse
from app.services.schema_service import SchemaService

SUPPORTED_KINDS = {"index", "documentation"}
MAX_COMMENT_LENGTH = 1000
MAX_INDEX_COLUMNS = 8

_IDENTIFIER = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_]*)'
_QUALIFIED_IDENTIFIER = rf"{_IDENTIFIER}(?:\s*\.\s*{_IDENTIFIER})?"
_INDEX_SQL_RE = re.compile(
    rf"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?"
    rf"(?:IF\s+NOT\s+EXISTS\s+)?{_QUALIFIED_IDENTIFIER}\s+ON\s+"
    rf"(?P<table>{_QUALIFIED_IDENTIFIER})\s*"
    rf"\((?P<columns>[^()]*)\)\s*;?\s*$",
    re.IGNORECASE | re.DOTALL,
)


class ApplyBlockedError(Exception):
    """Mudança não pode ser aplicada; carrega a prévia com os bloqueios."""

    def __init__(self, preview: ApplyPreview):
        self.preview = preview
        super().__init__("; ".join(preview.blockers) or "Aplicação bloqueada.")


@dataclass
class ApplyContext:
    """Dependências necessárias para pré-visualizar/aplicar uma mudança."""

    app_db: Session
    analyzed_engine: Engine
    write_engine: Engine | None
    persona: str
    schema: str = "public"
    warnings: list[str] = field(default_factory=list)


def _quote_ident(engine: Engine, value: str) -> str:
    """Cita um identificador de forma conservadora em qualquer dialeto."""
    return engine.dialect.identifier_preparer.quote_identifier(value)


def _quote_qualified(engine: Engine, schema: str, table: str) -> str:
    """Cita ``schema.tabela`` conforme o dialeto."""
    preparer = engine.dialect.identifier_preparer
    return f"{preparer.quote_identifier(schema)}.{preparer.quote_identifier(table)}"


def _quote_literal(value: str) -> str:
    """Escapa um literal de texto para DDL de comentário (PostgreSQL)."""
    cleaned = value.replace("\x00", " ").strip()
    return "'" + cleaned.replace("'", "''") + "'"


def _index_name(schema: str, table: str, column: str) -> str:
    """Gera um nome determinístico, curto e seguro para o índice."""
    digest = hashlib.sha1(f"{schema}.{table}.{column}".encode("utf-8")).hexdigest()[:8]
    base = f"idx_{table}_{column}_{digest}".lower()
    safe = "".join(char if char.isalnum() or char == "_" else "_" for char in base)
    return safe[:63]


def _unquote_identifier(value: str) -> str:
    """Remove aspas duplas de um identificador SQL, preservando o conteúdo."""
    value = value.strip()
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        return value[1:-1].replace('""', '"')
    return value


def _split_qualified(value: str) -> list[str]:
    """Divide ``schema.tabela`` (com ou sem aspas) em partes."""
    return [_unquote_identifier(part) for part in re.findall(_IDENTIFIER, value)]


def parse_column_list(value: str | None) -> list[str] | None:
    """Interpreta ``coluna`` ou ``a, b``; devolve ``None`` se inválido.

    O campo ``column_name`` guarda uma ou mais colunas separadas por vírgula.
    Nada aqui é executado: os nomes são validados contra o snapshot depois.
    """
    if value is None:
        return []
    text = value.strip()
    if not text:
        return []
    items = [item.strip() for item in text.split(",")]
    if len(items) > MAX_INDEX_COLUMNS:
        return None
    columns: list[str] = []
    for item in items:
        if not re.fullmatch(_IDENTIFIER, item):
            return None
        columns.append(_unquote_identifier(item))
    return columns


def infer_index_columns(suggestion: Suggestion, table_name: str) -> list[str] | None:
    """Extrai as colunas de um ``CREATE INDEX`` candidato, sem executá-lo.

    Serve para sugestões antigas (migradas) em que ``column_name`` ficou vazio
    e o SQL candidato só existe como texto.
    """
    for text in (suggestion.suggested_sql or "", suggestion.rationale or ""):
        if not text:
            continue
        match = _INDEX_SQL_RE.search(text)
        if match is None:
            continue
        if re.search(r"\bUNIQUE\b", match.group(0), re.IGNORECASE):
            # A aplicação automática só cria índice simples; não descaracterize.
            continue
        qualified = _split_qualified(match.group("table"))
        if not qualified or qualified[-1].casefold() != table_name.casefold():
            continue
        columns = parse_column_list(match.group("columns"))
        if columns:
            return columns
    return None


def unsupported_index_proposal(suggestion: Suggestion) -> str | None:
    """Detecta propostas de índice que a aplicação automática não reproduz."""
    text = f"{suggestion.suggested_sql or ''}\n{suggestion.rationale or ''}"
    if re.search(r"\bDROP\s+INDEX\b", text, re.IGNORECASE):
        return (
            "A sugestão propõe remover um índice; a aplicação automática só cria "
            "índices. Aplique o SQL candidato manualmente."
        )
    if re.search(r"\bCREATE\s+UNIQUE\s+INDEX\b", text, re.IGNORECASE):
        return (
            "A sugestão propõe um índice único; a aplicação automática cria apenas "
            "índices simples. Aplique o SQL candidato manualmente."
        )
    return None


class ChangeApplyService:
    """Orquestra prévia, execução e auditoria de mudanças no banco alvo."""

    def __init__(self, context: ApplyContext):
        self.context = context

    # -- prévia ----------------------------------------------------------
    def preview(self, suggestion: Suggestion) -> ApplyPreview:
        """Valida a sugestão e monta o SQL que seria executado."""
        blockers: list[str] = []
        warnings = list(self.context.warnings)
        action = (suggestion.kind or "").strip().casefold()

        if suggestion.applied_at is not None:
            blockers.append("Esta sugestão já foi aplicada.")
        if suggestion.status != "approved":
            blockers.append(
                "A sugestão precisa estar aprovada antes de ser aplicada "
                f"(status atual: {suggestion.status})."
            )
        if action not in SUPPORTED_KINDS:
            blockers.append(
                "Aplicação automática disponível apenas para 'index' e "
                "'documentation'. Para integridade/relacionamento, use o SQL "
                "candidato como referência e aplique manualmente."
            )
        if not settings.db_write_enabled:
            blockers.append("Escrita desativada: defina DB_WRITE_ENABLED=true.")
        if self.context.write_engine is None:
            blockers.append(
                "Conexão de escrita ausente: defina WRITE_DATABASE_URL com uma role "
                "de DDL que seja dona das tabelas do schema analisado "
                "(CREATE INDEX exige ownership; a role do armazenamento interno "
                "não serve)."
            )
        if self.context.write_engine is not None and (
            settings.write_database_url
            and str(self.context.write_engine.url)
            == str(self.context.analyzed_engine.url)
        ):
            blockers.append(
                "WRITE_DATABASE_URL é igual à conexão analisada (somente leitura). "
                "Use uma role de escrita dedicada."
            )

        sql: str | None = None
        if not blockers or action in SUPPORTED_KINDS:
            try:
                sql, more_blockers, more_warnings = self._build_sql(suggestion, action)
                blockers.extend(more_blockers)
                warnings.extend(more_warnings)
            except Exception as exc:  # validação defensiva
                blockers.append(f"Não foi possível montar o SQL: {exc}")

        return ApplyPreview(
            suggestion_id=suggestion.id,
            action=action,
            sql=sql,
            can_apply=not blockers,
            blockers=blockers,
            warnings=warnings,
        )

    def _find_table(self, table_name: str):
        snapshot = SchemaService(
            self.context.analyzed_engine, self.context.schema
        ).snapshot()
        target = table_name.casefold()
        return snapshot, next(
            (table for table in snapshot.tables if table.name.casefold() == target),
            None,
        )

    def _write_precondition_blockers(self, table_name: str, action: str) -> list[str]:
        """Confere conexão e privilégios da role de escrita antes de aplicar.

        ``get_write_engine`` cria a engine sem conectar; sem esta checagem uma
        senha errada só apareceria no momento da execução.
        """
        engine = self.context.write_engine
        if engine is None:
            return []
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except Exception as exc:
            detail = str(exc).strip().splitlines()[0][:240]
            return [
                "Não foi possível conectar com WRITE_DATABASE_URL "
                f"({detail}). Confira host, porta, senha e usuário (role)."
            ]
        if engine.dialect.name != "postgresql":
            return []
        try:
            with engine.connect() as connection:
                row = connection.execute(
                    text(
                        "SELECT current_user AS role, "
                        "(SELECT rolsuper FROM pg_roles WHERE rolname = current_user) "
                        "AS is_super, "
                        "has_schema_privilege(current_user, :schema, 'CREATE') "
                        "AS can_create, "
                        "pg_get_userbyid(c.relowner) AS owner "
                        "FROM pg_class c "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = :schema AND c.relname = :table "
                        "AND c.relkind IN ('r', 'p')"
                    ),
                    {"schema": self.context.schema, "table": table_name},
                ).mappings().first()
        except Exception:
            return []
        if row is None:
            return [
                f"Tabela {table_name!r} não encontrada na conexão de escrita; "
                "confirme que WRITE_DATABASE_URL aponta para o banco analisado."
            ]
        problems: list[str] = []
        if action == "index" and not row["can_create"]:
            problems.append(
                f"A role de escrita {row['role']!r} não tem privilégio CREATE "
                f"no schema {self.context.schema!r}."
            )
        if not row["is_super"] and row["owner"] != row["role"]:
            problems.append(
                f"A role de escrita {row['role']!r} não é dona da tabela "
                f"{table_name!r} (owner: {row['owner']!r}); CREATE INDEX e "
                "COMMENT ON exigem ownership."
            )
        return problems

    def _build_sql(
        self, suggestion: Suggestion, action: str
    ) -> tuple[str | None, list[str], list[str]]:
        """Gera SQL server-side a partir de campos validados."""
        blockers: list[str] = []
        warnings = [
            "SQL gerado pelo servidor a partir de metadados validados; "
            "o SQL candidato da IA não é executado."
        ]
        engine = self.context.write_engine or self.context.analyzed_engine
        snapshot, table = self._find_table(suggestion.table_name)
        if table is None:
            return None, ["Tabela não encontrada no schema analisado."], warnings

        qualified = _quote_qualified(engine, self.context.schema, table.name)
        columns = parse_column_list(suggestion.column_name)
        if columns is None:
            return (
                None,
                [
                    "Coluna alvo (column_name) inválida. Use um identificador ou "
                    "uma lista separada por vírgulas."
                ],
                warnings,
            )

        blockers.extend(self._write_precondition_blockers(table.name, action))

        if action == "index":
            unsupported = unsupported_index_proposal(suggestion)
            if unsupported:
                return None, [unsupported], warnings
            inferred = False
            if not columns:
                inferred_columns = infer_index_columns(suggestion, table.name)
                if inferred_columns:
                    columns = inferred_columns
                    inferred = True
            if not columns:
                return (
                    None,
                    [
                        "Informe a coluna alvo (column_name) para gerar o índice. "
                        "Você também pode preencher o SQL candidato com um CREATE INDEX "
                        "para que as colunas sejam extraídas dele. "
                        "Edite a sugestão antes de aplicar."
                    ],
                    warnings,
                )

            available = {item.name.casefold(): item.name for item in table.columns}
            resolved: list[str] = []
            for name in columns:
                canonical = available.get(name.casefold())
                if canonical is None:
                    return (
                        None,
                        [f"Coluna {name!r} não existe na tabela {table.name!r}."],
                        warnings,
                    )
                if canonical not in resolved:
                    resolved.append(canonical)
            if not resolved:
                return (
                    None,
                    ["Informe ao menos uma coluna alvo para gerar o índice."],
                    warnings,
                )
            if inferred:
                warnings.append(
                    "Colunas extraídas do SQL candidato da sugestão porque "
                    "column_name estava vazio; o SQL executado é gerado pelo servidor."
                )

            indexed_leading = {
                index.column_names[0].casefold()
                for index in table.indexes
                if index.column_names
            }
            indexed_leading.update(item.casefold() for item in table.primary_key)
            indexed_columns = [
                tuple(item.casefold() for item in index.column_names)
                for index in table.indexes
                if index.column_names
            ]
            if table.primary_key:
                indexed_columns.append(
                    tuple(item.casefold() for item in table.primary_key)
                )
            target_columns = tuple(item.casefold() for item in resolved)

            if len(target_columns) == 1:
                if target_columns[0] in indexed_leading:
                    return (
                        None,
                        [
                            f"A coluna {resolved[0]!r} já é a primeira coluna de um índice "
                            "ou da chave primária; criar outro índice seria redundante."
                        ],
                        warnings,
                    )
            elif any(
                existing[: len(target_columns)] == target_columns
                for existing in indexed_columns
            ):
                return (
                    None,
                    [
                        "Já existe um índice com essas colunas na mesma ordem; "
                        "criar outro índice seria redundante."
                    ],
                    warnings,
                )
            elif target_columns[0] in indexed_leading:
                warnings.append(
                    f"A coluna {resolved[0]!r} já é a primeira coluna de um índice; "
                    "avalie se o índice composto é realmente necessário."
                )

            index_name = _index_name(
                self.context.schema, table.name, "_".join(resolved)
            )
            index_ref = _quote_ident(engine, index_name)
            if engine.dialect.name == "sqlite":
                # SQLite aceita o *nome do índice* qualificado com o schema; a
                # tabela no ON não. No PostgreSQL o nome do índice NÃO pode ser
                # qualificado: ele é criado no mesmo schema da tabela.
                index_ref = (
                    f"{engine.dialect.identifier_preparer.quote_identifier(self.context.schema)}."
                    f"{index_ref}"
                )
                target = _quote_ident(engine, table.name)
            else:
                target = qualified
            column_sql = ", ".join(_quote_ident(engine, item) for item in resolved)
            sql = f"CREATE INDEX {index_ref} ON {target} ({column_sql});"
            return sql, blockers, warnings

        # documentation -> COMMENT ON
        if engine.dialect.name != "postgresql":
            return (
                None,
                [
                    "Comentários de documentação são suportados automaticamente "
                    "apenas em PostgreSQL. Gere e aplique manualmente neste SGBD."
                ],
                warnings,
            )
        if len(columns) > 1:
            return (
                None,
                ["Comentário de documentação aceita apenas uma coluna alvo."],
                warnings,
            )
        comment = (suggestion.description or "").strip()
        if not comment:
            return None, ["Descrição vazia; não há comentário para aplicar."], warnings
        if len(comment) > MAX_COMMENT_LENGTH:
            comment = comment[:MAX_COMMENT_LENGTH]
            warnings.append(
                f"Comentário truncado em {MAX_COMMENT_LENGTH} caracteres."
            )
        if columns:
            column = columns[0]
            column_names = {item.name.casefold() for item in table.columns}
            if column.casefold() not in column_names:
                return (
                    None,
                    [f"Coluna {column!r} não existe na tabela {table.name!r}."],
                    warnings,
                )
            sql = (
                f"COMMENT ON COLUMN {qualified}.{_quote_ident(engine, column)} "
                f"IS {_quote_literal(comment)};"
            )
        else:
            sql = f"COMMENT ON TABLE {qualified} IS {_quote_literal(comment)};"
        return sql, blockers, warnings

    # -- execução --------------------------------------------------------
    def apply(self, suggestion: Suggestion) -> ApplyResponse:
        """Executa a mudança se a prévia permitir e audita o resultado."""
        preview = self.preview(suggestion)
        if not preview.can_apply or not preview.sql:
            raise ApplyBlockedError(preview)

        engine = self.context.write_engine
        assert engine is not None  # garantido pela prévia
        started = time.perf_counter()
        error: str | None = None
        success = False
        try:
            with engine.begin() as connection:
                connection.execute(text(preview.sql))
            success = True
        except Exception as exc:  # o erro é auditado e devolvido ao cliente
            error = str(exc)[:2000]
        duration_ms = int((time.perf_counter() - started) * 1000)

        now = datetime.now(timezone.utc)
        if success:
            suggestion.applied_at = now
            suggestion.applied_by = self.context.persona
            suggestion.apply_error = None
        else:
            suggestion.apply_error = error

        log = ApplyLog(
            suggestion_id=suggestion.id,
            persona=self.context.persona,
            action=preview.action,
            sql_text=preview.sql,
            success=success,
            error=error,
            duration_ms=duration_ms,
        )
        self.context.app_db.add(log)
        self.context.app_db.commit()
        self.context.app_db.refresh(log)
        self.context.app_db.refresh(suggestion)

        return ApplyResponse(
            suggestion_id=suggestion.id,
            action=preview.action,
            success=success,
            sql=preview.sql,
            error=error,
            applied_at=suggestion.applied_at,
            applied_by=suggestion.applied_by,
            log_id=log.id,
        )
