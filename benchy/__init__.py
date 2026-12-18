"""Benchy — hands-off benchmarking and evaluation for coding agents.

The product control plane lives here. The measurement kernel is
``benchy.kernel`` (contracts, evidence primitives, gateways, sandboxes); Benchy adds
onboarding, planning, a durable queue, Guardian recovery, the live API/web
console, reports, and portable evidence bundles.
"""

__version__ = "2.1.0"
PRODUCT = "Benchy"
KERNEL = "benchy.kernel"
SCHEMA_VERSION = 1
