"""Deterministic dual-layer image archive: standalone lossy preview plus bound residuals."""

from .archive import ArchiveSession, BuildResult, build_archive, verify_archive
from .raster import Raster
from .residual import ResidualArchive

__all__ = [
    "ArchiveSession",
    "BuildResult",
    "Raster",
    "ResidualArchive",
    "build_archive",
    "verify_archive",
]
__version__ = "1.0.0"
