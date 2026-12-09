from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("bankfetch-mcp")
except PackageNotFoundError:
    __version__ = "0.0.0"
