"""GuruFocus ticker -> URL map, loaded from stocks.json next to this file."""
import json
from pathlib import Path

GURUFOCUS_STOCK_SYMBOLS_PATH = Path(__file__).parent / "stocks.json"

with open(GURUFOCUS_STOCK_SYMBOLS_PATH, "r") as f:
    GURUFOCUS_STOCK_SYMBOLS_DICT = json.load(f)

GURUFOCUS_STOCK_SYMBOLS_DICT_NO_DUPLICATE = {}
for _symbol in GURUFOCUS_STOCK_SYMBOLS_DICT:
    _clean_symbol = _symbol.split("(")[0].strip()
    if _clean_symbol not in GURUFOCUS_STOCK_SYMBOLS_DICT_NO_DUPLICATE:
        GURUFOCUS_STOCK_SYMBOLS_DICT_NO_DUPLICATE[_clean_symbol] = GURUFOCUS_STOCK_SYMBOLS_DICT[_symbol]
