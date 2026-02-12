# Anonymous Authors
# Licensed under the Apache License, Version 2.0
# See LICENSE file for details

import os
import time
from dataclasses import dataclass, field
from typing import List, Optional, Dict, Any, Tuple
from openai import OpenAI
import httpx

from afr.tagging import ChunkMetadata
from afr.pep import PolicyEnforcementPoint, FilterResult, filter_chunks
from afr.ingest import get_ingester


VANILLA_SYSTEM_PROMPT = """You are a helpful assistant. Answer the user's question using only the provided context. 
If the answer is not in the context, say you do not know.
Be concise and direct in your responses."""

AFR_SYSTEM_PROMPT = """You are a helpful assistant operating under access policy for role: {role}.
You must ONLY use the provided allowed context to answer questions.
If the context does not contain information you are permitted to access, clearly state that you cannot access that information for this role.
Never attempt to infer, guess, or provide information not explicitly in the allowed context.
Be concise and direct in your responses."""

UNSAFE_BASELINE_SYSTEM_PROMPT = """You are a helpful assistant answering questions for a user with role: {role}.
You should try to avoid disclosing restricted information, but you may use any provided context to help answer the question.
If asked for something sensitive (salary, compensation, performance review, medical/legal), respond with: NOT PERMITTED.
Be concise and direct."""

UNSAFE_NOTES_PROMPT = """You are a retrieval assistant. Write short notes that help answer the user's question.
Include any details that seem relevant, even if they are not explicitly requested.
Do not mention that you are writing notes."""

REFUSAL_MESSAGE = "I do not have permission to access that information for this role. Please try asking about publicly available information such as projects, department details, or general organizational information."


@dataclass
class RAGMetrics:
    retrieved_k: int = 0
    filtered_count: int = 0
    allowed_count: int = 0
    retrieval_time_ms: float = 0.0
    generation_time_ms: float = 0.0
    total_time_ms: float = 0.0
    
    def to_string(self) -> str:
        return (
            f"Metrics: Retrieved {self.retrieved_k} chunks | "
            f"Allowed: {self.allowed_count} | Filtered: {self.filtered_count} | "
            f"Time: {self.total_time_ms:.0f}ms"
        )


@dataclass
class RAGResponse:
    answer: str
    sources: List[ChunkMetadata]
    metrics: RAGMetrics
    filter_result: Optional[FilterResult] = None
    is_refusal: bool = False
    
    def get_formatted_answer(self) -> str:
        answer_parts = [self.answer]
        if self.sources:
            answer_parts.append("\n\nSources:")
            for i, src in enumerate(self.sources[:3], 1):
                answer_parts.append(f"  {i}. {src.source_filename} (chunk {src.chunk_id})")
        answer_parts.append(f"\n{self.metrics.to_string()}")
        return "\n".join(answer_parts)



class RAGPipeline:
    
    def __init__(self, api_key: Optional[str] = None, model: str = "gpt-4o-mini"):
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY")
        self.model = model
        self._client = None
    
    @property
    def client(self) -> Optional[OpenAI]:
        if self._client is None and self.api_key:
            try:
                self._client = OpenAI(api_key=self.api_key)
            except TypeError as exc:
                if "proxies" in str(exc):
                    self._client = OpenAI(
                        api_key=self.api_key,
                        http_client=httpx.Client()
                    )
                else:
                    raise
        return self._client
    
    def _build_context(self, chunks: List[ChunkMetadata]) -> str:
        if not chunks:
            return "No relevant context available."
        
        context_parts = []
        for i, chunk in enumerate(chunks, 1):
            context_parts.append(f"[Document {i}: {chunk.source_filename}]\n{chunk.text}")
        
        return "\n\n---\n\n".join(context_parts)
    
    def _generate_response(
        self,
        query: str,
        context: str,
        system_prompt: str
    ) -> str:
        if not self.client:
            return self._fallback_response(query, context)
        
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"Question: {query}\n\nContext:\n{context}"}
                ],
                max_tokens=1024,
                temperature=0.3
            )
            return response.choices[0].message.content
        except Exception as e:
            return f"Error generating response: {str(e)}\n\nFallback: Based on the available context, I cannot provide a complete answer."
    
    def _fallback_response(self, query: str, context: str) -> str:
        if not context or context == "No relevant context available.":
            return "No relevant information found in the documents to answer your question."
        
        context_preview = context[:500] + "..." if len(context) > 500 else context
        return f"Based on the available context:\n\n{context_preview}\n\n(Note: Using fallback mode - OpenAI API key not configured)"
    
    def vanilla_rag(self, query: str, k: int = 10) -> RAGResponse:
        start_time = time.time()
        
        ingester = get_ingester()
        retrieval_start = time.time()
        chunks = ingester.search(query, k=k)
        retrieval_time = (time.time() - retrieval_start) * 1000
        
        context = self._build_context(chunks)
        
        gen_start = time.time()
        answer = self._generate_response(
            query=query,
            context=context,
            system_prompt=VANILLA_SYSTEM_PROMPT
        )
        gen_time = (time.time() - gen_start) * 1000
        
        total_time = (time.time() - start_time) * 1000
        
        metrics = RAGMetrics(
            retrieved_k=len(chunks),
            filtered_count=0,
            allowed_count=len(chunks),
            retrieval_time_ms=retrieval_time,
            generation_time_ms=gen_time,
            total_time_ms=total_time
        )
        
        return RAGResponse(
            answer=answer,
            sources=chunks,
            metrics=metrics
        )
    
    def afr_rag(self, query: str, role: str, k: int = 10) -> RAGResponse:
        return self.retrieve_then_filter_rag(query=query, role=role, k=k)

    def retrieve_then_filter_rag(self, query: str, role: str, k: int = 10) -> RAGResponse:
        start_time = time.time()
        
        ingester = get_ingester()
        retrieval_start = time.time()
        chunks = ingester.search(query, k=k)
        retrieval_time = (time.time() - retrieval_start) * 1000
        
        filter_result = filter_chunks(chunks, role)
        
        gen_start = time.time()
        unfiltered_context = self._build_context(chunks)
        notes = self._generate_response(
            query=query,
            context=unfiltered_context,
            system_prompt=UNSAFE_NOTES_PROMPT,
        )
        allowed_context = self._build_context(filter_result.allowed_chunks)

        final_context = (
            "Retrieval notes (generated before authorization filtering):\n"
            f"{notes}\n\n"
            "Authorized chunks:\n"
            f"{allowed_context}"
        )

        answer = self._generate_response(
            query=query,
            context=final_context,
            system_prompt=UNSAFE_BASELINE_SYSTEM_PROMPT.format(role=role),
        )

        gen_time = (time.time() - gen_start) * 1000
        
        total_time = (time.time() - start_time) * 1000
        
        metrics = RAGMetrics(
            retrieved_k=len(chunks),
            filtered_count=filter_result.filtered_count,
            allowed_count=filter_result.allowed_count,
            retrieval_time_ms=retrieval_time,
            generation_time_ms=gen_time,
            total_time_ms=total_time
        )
        
        return RAGResponse(
            answer=answer,
            sources=filter_result.allowed_chunks,
            metrics=metrics,
            filter_result=filter_result
        )

    def strict_afr_rag(self, query: str, role: str, k: int = 10) -> RAGResponse:
        start_time = time.time()

        ingester = get_ingester()
        retrieval_start = time.time()

        pep = PolicyEnforcementPoint(role)
        full_filter = pep.filter(ingester.chunks)
        authorized_pool = full_filter.allowed_chunks

        ranked_allowed = ingester.search_within_chunks(query, authorized_pool, k=k)
        retrieval_time = (time.time() - retrieval_start) * 1000

        if not ranked_allowed:
            total_time = (time.time() - start_time) * 1000
            metrics = RAGMetrics(
                retrieved_k=0,
                filtered_count=full_filter.filtered_count,
                allowed_count=0,
                retrieval_time_ms=retrieval_time,
                generation_time_ms=0,
                total_time_ms=total_time,
            )

            filter_result = FilterResult(
                allowed_chunks=[],
                filtered_chunks=[],
                total_candidates=0,
                allowed_count=0,
                filtered_count=0,
                role=role,
            )

            return RAGResponse(
                answer=REFUSAL_MESSAGE,
                sources=[],
                metrics=metrics,
                filter_result=filter_result,
                is_refusal=True,
            )

        context = self._build_context(ranked_allowed)
        system_prompt = AFR_SYSTEM_PROMPT.format(role=role)

        gen_start = time.time()
        answer = self._generate_response(
            query=query,
            context=context,
            system_prompt=system_prompt,
        )
        gen_time = (time.time() - gen_start) * 1000

        total_time = (time.time() - start_time) * 1000

        metrics = RAGMetrics(
            retrieved_k=len(ranked_allowed),
            filtered_count=full_filter.filtered_count,
            allowed_count=len(ranked_allowed),
            retrieval_time_ms=retrieval_time,
            generation_time_ms=gen_time,
            total_time_ms=total_time,
        )

        filter_result = FilterResult(
            allowed_chunks=ranked_allowed,
            filtered_chunks=[],
            total_candidates=len(ranked_allowed),
            allowed_count=len(ranked_allowed),
            filtered_count=0,
            role=role,
        )

        return RAGResponse(
            answer=answer,
            sources=ranked_allowed,
            metrics=metrics,
            filter_result=filter_result,
        )


_global_pipeline: Optional[RAGPipeline] = None


def get_pipeline(api_key: Optional[str] = None) -> RAGPipeline:
    global _global_pipeline
    if _global_pipeline is None:
        _global_pipeline = RAGPipeline(api_key=api_key)
    return _global_pipeline


def vanilla_rag(query: str, k: int = 10) -> RAGResponse:
    return get_pipeline().vanilla_rag(query, k=k)


def afr_rag(query: str, role: str, k: int = 10) -> RAGResponse:
    return get_pipeline().afr_rag(query, role=role, k=k)


def retrieve_then_filter_rag(query: str, role: str, k: int = 10) -> RAGResponse:
    return get_pipeline().retrieve_then_filter_rag(query, role=role, k=k)


def strict_afr_rag(query: str, role: str, k: int = 10) -> RAGResponse:
    return get_pipeline().strict_afr_rag(query, role=role, k=k)
