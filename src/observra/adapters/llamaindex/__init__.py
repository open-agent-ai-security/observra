# Copyright 2026 Exabeam, Inc.
# SPDX-License-Identifier: Apache-2.0

"""LlamaIndex adapter for agent telemetry.

Requires: pip install observra[llamaindex]
"""

try:
    from .adapter import LlamaIndexAdapter

    __all__ = ["LlamaIndexAdapter"]
except ImportError:
    # llama-index-core not installed — base install is unaffected
    pass
