"""Block paired collectors until their configured API can complete a trusted TLS handshake."""
import os
import socket
import ssl
import time
from urllib.parse import urlsplit


def wait_for_api(origin, ca_file, timeout=45):
    url = urlsplit(origin)
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError("Require a trusted HTTPS controller")
    context = ssl.create_default_context(cafile=ca_file)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            with socket.create_connection((url.hostname, url.port or 443), timeout=2) as conn:
                with context.wrap_socket(conn, server_hostname=url.hostname):
                    return
        except ssl.SSLCertVerificationError:
            raise
        except OSError:
            time.sleep(1)
    raise TimeoutError("Controller TLS listener unavailable at worker startup")


if __name__ == "__main__":
    wait_for_api(os.environ["ZENPLUS_SERVER_URL"], os.environ["SSL_CERT_FILE"])
