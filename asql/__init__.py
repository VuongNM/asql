"""ASQL: SQL with variables (LET), constants (CONST) and deep namespaces."""
from .lexer import AsqlError, tokenize
from .parser import parse_module
from .project import Project
from .engine import Engine
from .shell import Session

__version__ = "0.1.0"
__all__ = ["AsqlError", "Engine", "Project", "Session", "parse_module", "tokenize"]
