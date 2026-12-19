"""
Disable TLS verification for curl_cffi + requests sessions.

Needed when running behind a corporate TLS-intercepting proxy where the
local certificate store cannot validate Yahoo Finance / Chartink certs.
Import this module once at process start (before yfinance / requests use).
"""
from __future__ import annotations

import os
import warnings

# --- requests ---
try:
    import requests
    from requests.sessions import Session as _ReqSession

    _orig_req_init = _ReqSession.__init__

    def _req_init(self, *a, **kw):  # type: ignore[no-redef]
        _orig_req_init(self, *a, **kw)
        self.verify = False

    _ReqSession.__init__ = _req_init  # type: ignore[assignment]
    from urllib3.exceptions import InsecureRequestWarning

    warnings.simplefilter("ignore", InsecureRequestWarning)
except Exception:
    pass

# --- curl_cffi (used internally by yfinance >= 0.2.50) ---
try:
    from curl_cffi import requests as _ccr

    _orig_cc_init = _ccr.Session.__init__

    def _cc_init(self, *a, **kw):  # type: ignore[no-redef]
        kw.setdefault("verify", False)
        _orig_cc_init(self, *a, **kw)

    _ccr.Session.__init__ = _cc_init  # type: ignore[assignment]

    # Also patch module-level get/post/request defaults.
    for _name in ("get", "post", "request", "head", "put", "delete", "patch"):
        _fn = getattr(_ccr, _name, None)
        if _fn is None:
            continue

        def _make(fn):
            def _wrap(*a, **kw):
                kw.setdefault("verify", False)
                return fn(*a, **kw)

            return _wrap

        setattr(_ccr, _name, _make(_fn))
except Exception:
    pass

os.environ.setdefault("PYTHONWARNINGS", "ignore:Unverified HTTPS request")

