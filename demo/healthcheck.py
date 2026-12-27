"""Probe the same port used by serve.py, including Railway's injected PORT."""
import os
from urllib.request import urlopen


def health_url():
    return f"http://127.0.0.1:{int(os.environ.get('PORT', '8000'))}/health/ready"


if __name__ == '__main__':
    with urlopen(health_url(), timeout=3) as response:
        response.read()
