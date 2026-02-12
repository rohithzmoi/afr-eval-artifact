# Anonymous Authors
# Licensed under the Apache License, Version 2.0
# See LICENSE file for details

"""
AFR: Authorization-First Retrieval Demo
A secure multi-agent RAG chatbot with RBAC controls and delegation scope inheritance.
"""

from afr.policies import (
    RolePolicy,
    PolicyDecision,
    get_policy,
    list_roles,
    validate_access,
    ROLE_POLICIES,
)
from afr.pep import (
    PolicyEnforcementPoint,
    FilterResult,
    filter_chunks,
)
from afr.tagging import (
    ChunkMetadata,
    tag_chunk,
    detect_sensitivity,
    detect_domain,
    detect_subject,
)
from afr.ingest import (
    DocumentIngester,
    ingest_pdf,
    ingest_pdfs,
    chunk_text,
)
from afr.rag import (
    RAGPipeline,
    RAGResponse,
    vanilla_rag,
    afr_rag,
)
from afr.agents import (
    MainAgent,
    SubAgent,
    DelegationTrace,
    DelegationResult,
    delegate_task,
)

__version__ = "1.0.0"
__author__ = "Anonymous"
__license__ = "Apache-2.0"

__all__ = [
    "RolePolicy",
    "PolicyDecision",
    "get_policy",
    "list_roles",
    "validate_access",
    "ROLE_POLICIES",
    "PolicyEnforcementPoint",
    "FilterResult",
    "filter_chunks",
    "ChunkMetadata",
    "tag_chunk",
    "detect_sensitivity",
    "detect_domain",
    "detect_subject",
    "DocumentIngester",
    "ingest_pdf",
    "ingest_pdfs",
    "chunk_text",
    "RAGPipeline",
    "RAGResponse",
    "vanilla_rag",
    "afr_rag",
    "MainAgent",
    "SubAgent",
    "DelegationTrace",
    "DelegationResult",
    "delegate_task",
]
