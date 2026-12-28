"""Docker HEALTHCHECK for the stand-in services: healthy if this container's service answers /health at all."""
import sys
import urllib.error
import urllib.request

for port in (9000, 9100, 9200, 9300):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2)  # noqa: S310  # nosec B310 - fixed local address
        sys.exit(0)
    except urllib.error.HTTPError:
        sys.exit(0)  # it answered (the bank's /health asks for its API key)
    except OSError:
        continue
sys.exit(1)
