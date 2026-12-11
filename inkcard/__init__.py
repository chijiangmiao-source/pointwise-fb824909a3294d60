"""inkcard —— 墨区曲线闪存卡库。

公开接口：
    inkcard.open(card) -> InkCard
    card.calibrate(i, curve) -> None
    card.mix(ids, t) -> list
    card.read(b, p) / card.program(b, p, data) / card.erase(b) / card.wear(b)

卡物理规格：16 块 x 8 页 x 544 字节，块/页号从 0 起。
"""

from .constants import (
    BLOCKS,
    PAGES_PER_BLOCK,
    PAGE_SIZE,
    CURVE_SIZE,
    ZONES,
    MAX_DENSITY,
    ERASE_LIMIT,
)
from .card import (
    CardError,
    CardEndOfLife,
    ForcedStop,
    HalfErasePaused,
    FileCard,
)
from .ftl import InkCard, open as open_card

open = open_card

__all__ = [
    "open",
    "InkCard",
    "FileCard",
    "CardError",
    "CardEndOfLife",
    "ForcedStop",
    "HalfErasePaused",
    "BLOCKS",
    "PAGES_PER_BLOCK",
    "PAGE_SIZE",
    "CURVE_SIZE",
    "ZONES",
    "MAX_DENSITY",
    "ERASE_LIMIT",
]
