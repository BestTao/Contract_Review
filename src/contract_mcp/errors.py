class ContractMcpError(Exception):
    """Base error for explicit MCP tool failures."""


class ValidationError(ContractMcpError):
    """Raised when tool input is invalid."""


class DownloadError(ContractMcpError):
    """Raised when an OSS file cannot be downloaded."""


class ConfigurationError(ContractMcpError):
    """Raised when required runtime configuration is missing or invalid."""


class ObjectStorageError(ContractMcpError):
    """Raised when configured object storage cannot complete an operation."""
