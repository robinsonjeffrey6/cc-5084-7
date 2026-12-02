class DualArchiveError(Exception):
    """Base class for archive creation, verification, and reconstruction errors."""


ArchiveError = DualArchiveError


class UnsupportedRaster(DualArchiveError):
    pass


class PngDecodeError(DualArchiveError):
    pass


class DigestMismatch(DualArchiveError):
    pass


class CorrectionFormatError(DualArchiveError):
    pass


class ResidualOverflow(DualArchiveError):
    pass


class ReconstructionRangeError(DualArchiveError):
    pass


class BaseBlockUnavailable(DualArchiveError):
    def __init__(self, message, rect=None, base_tiles=None):
        super().__init__(message)
        self.rect = rect
        self.base_tiles = base_tiles or []
