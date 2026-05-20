import logging
from urllib.parse import urlparse


class TelegramHttpxLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "httpx":
            return True

        if record.msg != 'HTTP Request: %s %s "%s %d %s"' or len(record.args) != 5:
            return True

        method, url, http_version, status_code, reason_phrase = record.args
        parsed_url = urlparse(str(url))

        if parsed_url.netloc != "api.telegram.org":
            return True

        path_parts = [part for part in parsed_url.path.split("/") if part]
        if len(path_parts) < 2 or not path_parts[0].startswith("bot"):
            return True

        endpoint = path_parts[-1]
        if status_code == 200:
            record.msg = "HTTP Request TELEGRAM_API %s"
            record.args = (endpoint,)
            return True

        record.msg = 'HTTP Request TELEGRAM_API %s "%s %d %s"'
        record.args = (endpoint, http_version, status_code, reason_phrase)
        return True


def install_telegram_httpx_log_filter() -> None:
    httpx_logger = logging.getLogger("httpx")
    if any(isinstance(log_filter, TelegramHttpxLogFilter) for log_filter in httpx_logger.filters):
        return
    httpx_logger.addFilter(TelegramHttpxLogFilter())
