"""Network-capable auth adapters, isolated the same way `provider_adapters/` is.

`tests/test_offline.py` bans a socket-capable import from every module in the
package except the ones its `MAY_IMPORT` names. `oauth_verifier.py` here is one
of them, as `codecalc/provider_adapters/piston.py` is for its own outbound HTTP.

`codecalc/server.py` never imports this package at module scope. It is
imported lazily, inside `_http_auth()`, only when `CODECALC_OAUTH_ISSUER` (or
`--oauth-issuer`) is actually set — activated only by explicit configuration,
same as the Piston/strict-execution adapters.
"""

from __future__ import annotations
