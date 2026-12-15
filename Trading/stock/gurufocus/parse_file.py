#!/usr/bin/env python3

from Trading.stock.gurufocus.gurufocus import GurufocusAnalyzer
from Trading.utils.cli import Named, JsonFileWriter
from Trading.utils.custom_logging import get_logger
from Trading.config.config import GURUFOCUS_DOWNLOADS_PATH
from typing import Optional, List
from Trading.utils.time import get_datetime_now_cet
from Trading.stock.gurufocus.stocks import GURUFOCUS_STOCK_SYMBOLS_DICT_NO_DUPLICATE
from Trading.utils.html_utils import scrape_url_sync
from stateful_data_processor.file_rw import JsonFileRW
from stateful_data_processor.processor import StatefulDataProcessor

LOGGER = get_logger(__file__)

class UrlGurufocusAnalyzer(GurufocusAnalyzer):
    def __init__(self, json_file_writer: JsonFileWriter, logger=None):
        super().__init__(json_file_writer, logger=logger)

    def process_item(self, item: str, iteration_index):
        global GURUFOCUS_STOCK_SYMBOLS_DICT_NO_DUPLICATE
        soup = scrape_url_sync(GURUFOCUS_STOCK_SYMBOLS_DICT_NO_DUPLICATE[item])
        super().process_item(item=item, soup=soup, iteration_index=iteration_index)

class URlScraper(StatefulDataProcessor):
    def __init__(self, json_file_writer: JsonFileWriter):
        # Initialize the base class
        super().__init__(json_file_writer, logger=LOGGER)

    def process_item(self, item: str, iteration_index):
        global GURUFOCUS_STOCK_SYMBOLS_DICT_NO_DUPLICATE
        soup = scrape_url_sync(GURUFOCUS_STOCK_SYMBOLS_DICT_NO_DUPLICATE[item])
        self.data[item] = str(soup)

if __name__ == "__main__":
    LOGGER.info("Starting Gurufocus analysis")
    LOGGER.info("First, scraping the URLs")
    now_date= get_datetime_now_cet().date()
    urls = list(GURUFOCUS_STOCK_SYMBOLS_DICT_NO_DUPLICATE.keys())

    filename = (
                GURUFOCUS_DOWNLOADS_PATH
                / f"{str(now_date)}-gurufocus-analysis.json"
            )
    LOGGER.info("Now, analyzing the scraped HTML")
    json_file_rw = JsonFileRW(filename)
    gf_analyzer = UrlGurufocusAnalyzer(json_file_rw, logger=LOGGER)
    gf_analyzer.run(items=urls)
    data = gf_analyzer.data
