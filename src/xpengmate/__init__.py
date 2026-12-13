"""xpengmate — an XPeng (小鹏) vehicle telemetry collector.

A Tesla-Mate-equivalent for XPeng vehicles: periodic polling of the XPeng
owner API, normalised into a local SQLite database, producing trip, odometer,
charging-session and energy-efficiency statistics.

Design constraints
------------------
* **Fail-closed.** Every cryptographic and protocol ambiguity that cannot be
  settled from recovered evidence raises instead of guessing. A silently wrong
  signature is worse than a loud error because it looks like a working client.
* **Evidence-linked.** Each non-obvious rule cites the binary address, dex file
  or source file it was recovered from. See ``PROVENANCE`` in this module.
* **Optional crypto.** Signing and offline request construction work with the
  standard library alone. AES is imported lazily and only needed for
  credential decryption and XP-Authorization construction.

Security note
-------------
This package talks to the vehicle owner's own account. It performs read-only
polling by default; ``--allow-control`` style mutating routes are not
implemented. Credentials are read from files the user already controls and are
never logged.
"""

__version__ = "0.4.0"

PROVENANCE = {
    "signing.hmac": "HMAC-SHA256 hex lowercase — Android SignUtils.sign "
                    "(dex14 /-/SignUtils.java:114-123)",
    "signing.canonical_sort": "literal, case-sensitive string order — Android "
                              "Collections.sort (SignUtils.java:125-142); iOS "
                              "compare:options:8 == NSAnchoredSearch "
                              "(macOS SDK NSString.h:56) == full-string literal "
                              "compare. NOTE: NSCaseInsensitiveSearch == 1, so "
                              "option 8 is NOT case-insensitive.",
    "signing.header_params": "only XP-/xp- prefixed headers participate, keys "
                             "upper-cased (SignUtils.java:87-97)",
    "signing.body_md5": "PUT/POST with non-empty body -> md5 of raw bytes, "
                        "else empty string (SignUtils.java:52-72). Android "
                        "does NOT do the iOS JSON-validity fallback.",
    "signing.two_pass": "sign once without XP-Authorization, wrap that "
                        "signature into XP-Authorization, sign again "
                        "(XpSignRequestInterceptorV2.java:70-83)",
    "header.xp_client": "device fingerprint string, fully reconstructible "
                        "(AppUtils.java:294-300 + SignUtils.java:29-36,164-177)",
    "header.xp_client_format": "k=v pairs joined by ';'; then the same format "
                               "appended with ';'; non-printable codepoints "
                               "replaced with '?' (SignUtils.java:144-162)",
    "envelope": "{\"code\": <int>, \"msg\": <str>, \"data\": <obj>} — "
                "ServerRes<T>; list payloads use {\"list\": [...]}",
    "endpoints": "recovered from dex15 module com.xiaopeng.link "
                 "(IExtApiService / IXpApiService / IVehicleInfoService) and "
                 "iOS XPVehicleExt pod; cross-validated on both platforms",
}