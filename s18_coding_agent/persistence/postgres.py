"""为原有 StateStore 提供 PostgreSQL 方言，保持课程服务的同一执行链。

StateStore 已通过 to_thread 隔离阻塞 I/O；此适配器使用 psycopg，Web 仓储使用
SQLAlchemy AsyncSession。schema 隔离项目，事务级 advisory lock 保留原子认领语义。
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row

from .database import SCHEMA


class Connection:
    def __init__(self, connection: Any) -> None:
        self.connection = connection

    @staticmethod
    def sql(query: str) -> str:
        query = query.replace("?", "%s")
        if "INSERT OR IGNORE" in query:
            query = query.replace("INSERT OR IGNORE", "INSERT") + " ON CONFLICT DO NOTHING"
        return query

    def execute(self, query: str, values: Sequence[Any] = ()) -> Any:
        if "INSERT INTO mailbox" in query:
            cursor = self.connection.execute(self.sql(query) + " RETURNING id", values)
            row = cursor.fetchone()
            return type("Inserted", (), {"lastrowid": row["id"]})()
        return self.connection.execute(self.sql(query), values)

    def executemany(self, query: str, values: Sequence[Sequence[Any]]) -> None:
        with self.connection.cursor() as cursor:
            cursor.executemany(self.sql(query), values)


class PostgresDatabase:
    def __init__(self, url: str, schema: str) -> None:
        if not re.fullmatch(r"agent_[a-z0-9_]{1,48}", schema):
            raise ValueError("无效的 Agent 数据库 schema")
        self.url = url.replace("postgresql+asyncpg://", "postgresql://")
        self.schema = schema

    def _open(self) -> Any:
        connection: Any = psycopg.connect(self.url, autocommit=True)
        connection.row_factory = dict_row
        return connection

    def initialize(self) -> None:
        schema = SCHEMA.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
        statements = [item.strip() for item in schema.split(";") if item.strip()]
        with self._open() as connection:
            with connection.transaction():
                connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (self.schema,))
                # schema 经正则限制，无法注入 SQL 标识符。锁覆盖 schema 的首次创建。
                connection.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
                connection.execute(f'SET LOCAL search_path TO "{self.schema}"')
                for statement in statements:
                    if not statement.startswith("PRAGMA"):
                        connection.execute(statement)

    @contextmanager
    def connect(self) -> Iterator[Connection]:
        with self._open() as connection:
            connection.execute(f'SET search_path TO "{self.schema}"')
            yield Connection(connection)

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[Connection]:
        with self.connect() as connection, connection.connection.transaction():
            if immediate:
                connection.connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))", (self.schema,)
                )
            yield connection
