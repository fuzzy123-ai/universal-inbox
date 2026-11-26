"""Loopback E2E fixture: explicit local-only deletion, no provider adapters.

The real CLI has no switch to enable deletion. This injection exists only in the
synthetic test process; production defaults and authorization stay unchanged.
"""
import universal_inbox.__main__ as cli


real_create_app = cli.create_app


def synthetic_app(*args, **kwargs):
    kwargs["deletion_adapters"] = {}
    return real_create_app(*args, **kwargs)


cli.create_app = synthetic_app
raise SystemExit(cli.main())
