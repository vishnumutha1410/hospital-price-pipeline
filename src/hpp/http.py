"""One shared HTTP session: polite user agent, timeouts and retries with backoff."""
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from hpp.config import USER_AGENT

TIMEOUT = (15, 120)  # (connect seconds, read seconds)


def session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    retry = Retry(
        total=4,
        backoff_factor=2,  # waits 2s, 4s, 8s, 16s between attempts
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "HEAD"),
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s
