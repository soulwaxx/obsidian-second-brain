"""Which uses a page's own ``x-osb-retrieval`` declaration allows (see docs/retrieval-policy.md).

The declaration is part of the page, so changing it changes the content hash that every
derived cache is checked against. A cache never grants permission: callers must apply the
policy to the live source whose text, path or metadata they are about to return.
"""
from declared_freshness import _VALIDATOR

KEY = _VALIDATOR.RETRIEVAL_POLICY_KEY
POLICIES = _VALIDATOR.RETRIEVAL_POLICIES
# Recorded in derived caches that leave excluded pages out; bump when the exclusion rules change.
SCHEME = "page-policy-v1"
policy = _VALIDATOR.retrieval_policy


def recallable(source: str) -> bool:
    """Automatic recall may use the page."""
    return policy(source) is None


def discoverable(source: str) -> bool:
    """Search, catalog, generated indexes and suggestions may name or quote the page."""
    return policy(source) in (None, "no-recall")


def readable(source: str) -> bool:
    """An explicit read, outline or report of this exact page is allowed."""
    return policy(source) != "withdrawn"


def misdeclared(source: str) -> bool:
    """The page counts as withdrawn only because its declaration could not be understood."""
    if policy(source) != "withdrawn":
        return False
    try:
        data, error = _VALIDATOR._parse_frontmatter_yaml(source.replace("\r\n", "\n").replace("\r", "\n"))
    except (AttributeError, IndexError, KeyError, TypeError, RecursionError):
        return True
    return bool(error) or not isinstance(data, dict) or _VALIDATOR._policy_keys(data) != [KEY] or data[KEY] != "withdrawn"
