"""healthassistant-importer: medical documents -> what you confirm -> Health Assistant."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("healthassistant-importer")
except PackageNotFoundError:  # pragma: no cover - only when run from a bare checkout
    __version__ = "0.0.0"
