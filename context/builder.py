from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from config.settings import get_settings
from context.ast_chunker import ASTChunker, CodeChunk
from context.git_analyzer import GitAnalyzer
from context.retriever import ContextRetriever, count_tokens

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)


@dataclass
class ContextBundle:
    error_id: str
    erroring_file: str | None
    erroring_function: str | None
    erroring_code: str | None
    related_functions: list[dict] = field(default_factory=list)
    recent_commits: list[dict] = field(default_factory=list)
    similar_past_bugs: list[dict] = field(default_factory=list)
    callers: list[dict] = field(default_factory=list)
    blame_info: dict | None = None
    total_tokens: int = 0
    trace_id: str | None = None
    # Blast radius report injected by Orchestrator after fix generation
    blast_radius: Any | None = None  # BlastRadiusReport | None

    def summary(self) -> str:
        br = ""
        if self.blast_radius:
            br = f", blast_risk={self.blast_radius.risk_level}"
        return (
            f"ContextBundle[id={self.error_id[:8]}, file={self.erroring_file}, "
            f"chunks={len(self.related_functions)}, commits={len(self.recent_commits)}, "
            f"tokens={self.total_tokens}{br}]"
        )


class ContextBuilder:
    def __init__(
        self,
        retriever: ContextRetriever | None,
        repo_path: str,
        enable_semantic_retrieval: bool | None = None,
    ) -> None:
        self._retriever = retriever
        self._repo_path = Path(repo_path).resolve()
        self._chunker = ASTChunker()
        self._git = GitAnalyzer(repo_path)
        self._settings = get_settings()
        self._semantic_enabled = (
            self._settings.enable_semantic_retrieval
            if enable_semantic_retrieval is None
            else bool(enable_semantic_retrieval)
        )

    async def build(self, error: dict) -> ContextBundle:
        from patch.workspace_manager import safe_join

        eid = error.get("id", "")
        fp = error.get("file_path")
        ln = error.get("line_number")
        svc = error.get("service")
        ec = error.get("error_class", "")
        msg = error.get("message", "")
        budget = self._settings.max_context_tokens
        used = 0
        b = ContextBundle(
            error_id=eid,
            erroring_file=fp,
            erroring_function=None,
            erroring_code=None,
            trace_id=error.get("trace_id"),
        )
        if fp:
            try:
                resolved_fp = safe_join(self._repo_path, fp)
            except ValueError:
                resolved_fp = None
            if resolved_fp is not None and resolved_fp.exists():
                chunks = self._chunker.chunk_file(str(resolved_fp), service=svc)
                ec_chunk = self._find_chunk(chunks, ln)
                if ec_chunk:
                    b.erroring_function = ec_chunk.display_name
                    b.erroring_code = ec_chunk.content
                    used += count_tokens(ec_chunk.content)
        query = f"{ec}: {msg}"
        semantic_ready = (
            self._semantic_enabled
            and self._retriever is not None
            and getattr(self._retriever, "_qdrant", None) is not None
        )
        code_budget = min(budget - used, 3000)
        if semantic_ready and code_budget > 200:
            related = await self._retriever.retrieve_relevant_code(
                query=query, error_file=fp, service=svc, token_budget=code_budget, limit=8
            )
            b.related_functions = related
            used += sum(count_tokens(c.get("content", "")) for c in related)
        bug_budget = min(budget - used, 1500)
        if semantic_ready and bug_budget > 200:
            b.similar_past_bugs = await self._retriever.retrieve_similar_errors(
                error_summary=query, error_class=ec, limit=5
            )
        if (budget - used) > 100:
            b.recent_commits = self._git.get_recent_commits(
                file_path=fp, days=self._settings.git_commit_history_days, max_commits=5
            )
        if fp and ln:
            b.blame_info = self._git.get_blame_info(fp, ln)
        b.total_tokens = used
        logger.info(b.summary())
        return b

    def _find_chunk(self, chunks: list[CodeChunk], ln: int | None) -> CodeChunk | None:
        if not chunks:
            return None
        if ln is None:
            return chunks[0]
        for c in chunks:
            if c.line_start <= ln <= c.line_end:
                return c
        return min(chunks, key=lambda c: abs(c.line_start - ln))
