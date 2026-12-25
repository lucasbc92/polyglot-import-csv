"""User-facing error taxonomy (shallow hierarchy, one class per failure category)."""


class BusinessException(Exception):
    """Base class for every error reported to the user by the CLI."""


class ConfigError(BusinessException):
    """Invalid JSON, JSON Schema violation, or DBMS without declared connection."""


class SourceError(BusinessException):
    """Unknown source, missing CSV file, or origin/source name collision."""


class MappingError(BusinessException):
    """Unknown column/index/range, or entity without a resolvable source."""


class DataValidationError(BusinessException):
    """Data rows break the import configuration (validation stage 3)."""


class ImportExecutionError(BusinessException):
    """Failure while connecting to or writing into a target DBMS."""


class JournalCorruptError(ImportExecutionError):
    """A record that is not the last one in a rollback journal does not load.

    Only the last record can be a torn tail (a write cut short); a bad record with
    more bytes after it means the file was damaged, and the journal is left as is.
    """

    def __init__(self, path, offset: int):
        self.path = path
        self.offset = offset
        super().__init__(f"The rollback journal {path} is corrupt at byte {offset}")


class DbmsUnavailableError(BusinessException):
    """A target DBMS does not answer, or its connection setting is invalid.

    Raised by the check that precedes every real import, after the headers
    are checked and before any data row is read or anything is written.
    """


class PendingRollbackError(BusinessException):
    """An interrupted import left a rollback journal that must be rolled back first."""


class TargetSchemaError(BusinessException):
    """An existing PostgreSQL or Cassandra table differs from what the import writes."""
