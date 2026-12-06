"""The tool registry the worker runs against."""

from __future__ import annotations

from sluice.tools import ToolRegistry

from lockkeeper.jira.gateway import JiraGateway
from lockkeeper.kb import KnowledgeBase
from lockkeeper.tools.reads import read_tools
from lockkeeper.tools.writes import WRITE_SPECS, make_adapter


def build_registry(gw: JiraGateway, kb: KnowledgeBase | None = None) -> ToolRegistry:
    """Register the read tools (`search_kb` too when `kb` is given) and the write adapters."""
    registry = ToolRegistry()
    for read in read_tools(gw, kb):
        registry.register(read)
    for spec in WRITE_SPECS:
        registry.register(make_adapter(gw, spec))
    return registry
