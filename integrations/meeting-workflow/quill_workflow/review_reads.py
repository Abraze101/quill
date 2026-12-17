"""One review open. Reuse TLS connections, never responses or meeting content."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from http.client import HTTPSConnection, RemoteDisconnected
import ssl
from urllib.parse import urlencode, urlsplit

from .drive_files import DETAIL
from .drive_upload import UploadNeedsReview, UploadRetryable, _id
from .resumable_drive import API, HTTPResponse, MAX_RESPONSE_BYTES


class ReusedConnectionClosed(UploadRetryable):
    """The peer dropped a previously working keep-alive connection."""


@contextmanager
def review_reads(root, parent, file_id):
    """Open only the three fixed Drive items checked around one download.

    Connect in parallel with token refresh. No URL, token or document request
    goes on the wire until the caller's normal guards have passed. The two
    metadata rounds still take place strictly before and after the download.
    """
    ids = (_id(root), _id(parent), _id(file_id))
    if len(set(ids)) != 3:
        raise UploadNeedsReview("Check the saved Drive item IDs")
    allowed = {API + "/" + item + "?" + urlencode({"fields": DETAIL}): item for item in ids}
    allowed[API + "/" + file_id + "?alt=media"] = file_id
    with read_connections(ids, allowed.get) as get:
        yield get


@contextmanager
def read_connections(ids, route):
    """Preconnect only to Drive, then run caller-allowlisted GETs for a single read."""
    service = urlsplit(API)
    context = ssl.create_default_context()
    with ExitStack() as stack:
        sockets = {}
        for item in ids:
            conn = HTTPSConnection(service.hostname, service.port, timeout=15, context=context)
            stack.callback(conn.close)
            sockets[item] = conn
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=5, thread_name_prefix="quill-review"))
        ready = {item: pool.submit(conn.connect) for item, conn in sockets.items()}
        used = set()

        def get(method, url, *, headers, body, timeout, max_response=MAX_RESPONSE_BYTES):
            # Each metadata round reads distinct IDs concurrently. A single
            # connection is never used by two workers at the same time.
            item = route(url)
            if method != "GET" or body is not None or item not in sockets:
                raise UploadNeedsReview("Unexpected request during review")
            ready[item].result()
            conn = sockets[item]
            conn.timeout = timeout
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            # Fixed HTTPS origin, no redirect handler, proxy or disk cache.
            parts = urlsplit(url)
            try:
                conn.request("GET", parts.path + "?" + parts.query, headers=headers)
                with conn.getresponse() as response:
                    if "Range" in headers and response.status != 206:
                        # Never drain a whole recording if the server ignored our range.
                        conn.close()
                        raise UploadNeedsReview("Drive did not return the requested audio range")
                    data = response.read(max_response + 1)
                    if len(data) > max_response:
                        raise UploadRetryable("Drive returned an oversized response")
                    used.add(item)
                    return HTTPResponse(response.status, dict(response.headers), data)
            except (BrokenPipeError, ConnectionResetError, RemoteDisconnected):
                if item in used:
                    raise ReusedConnectionClosed("Drive closed an idle review connection") from None
                raise

        try:
            yield get
        finally:
            sockets.clear()
