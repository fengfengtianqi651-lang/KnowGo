"""evaluation/rag_eval.py —— RAG 检索评测：Recall@3 / MRR + 消融

对 evaluation/rag_cases.py 的标注查询，对比 4 种检索配置：
  1. dense          只用向量检索（Chroma top-3 子块）
  2. hybrid         BM25 + Dense + RRF 融合（top-3 子块，不重排）
  3. hybrid+rerank  混合检索 9 候选 → LLM 重排取 top-3 子块
  4. full           Multi-Query + 混合检索 + LLM 重排 + 父块映射 + 长上下文重排
                    （AdvancedRAGPipeline 默认链路，top-3 父块）

命中判定：返回文档正文包含该用例的任一 gold 关键词；MRR 按首个命中文档的名次取倒数。
用法：.venv/bin/python -m evaluation.rag_eval
结果同时写入 evaluation/rag_eval_report.json。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable

from langchain_core.documents import Document

from app.rag.document_loader import DocumentManager
from app.rag.pipeline import AdvancedRAGPipeline
from app.rag.reranker import LLMReranker
from app.rag.retriever import AdvancedHybridRetriever
from app.rag.text_splitter import AdvancedParentDocumentSplitter
from app.rag.vectorstore import VectorStoreManager
from evaluation.rag_cases import RAG_CASES

TOP_K = 3
REPORT_PATH = Path(__file__).resolve().parent / "rag_eval_report.json"


def first_hit_rank(docs: list[Document], gold: list[str], k: int = TOP_K) -> int | None:
    """返回前 k 个文档里第一个包含 gold 关键词的 1-based 名次；未命中返回 None。"""
    for i, doc in enumerate(docs[:k], start=1):
        text = doc.page_content or ""
        if any(g in text for g in gold):
            return i
    return None


def score_config(name: str, retrieve_fn: Callable[[str], list[Document]]) -> dict:
    """对全部标注查询跑一个配置，返回 Recall@k / MRR / 平均延迟 / 未命中列表。"""
    ranks: list[int | None] = []
    latencies: list[float] = []
    misses: list[str] = []
    for case in RAG_CASES:
        t0 = time.perf_counter()
        docs = retrieve_fn(case.query)
        latencies.append(time.perf_counter() - t0)
        rank = first_hit_rank(docs, case.gold)
        ranks.append(rank)
        if rank is None:
            misses.append(case.query)
    n = len(ranks)
    hits = sum(1 for r in ranks if r is not None)
    mrr = sum(1.0 / r for r in ranks if r is not None) / n if n else 0.0
    return {
        "config": name,
        "n": n,
        "recall@3": round(hits / n, 4) if n else 0.0,
        "mrr": round(mrr, 4),
        "avg_latency_s": round(sum(latencies) / n, 3) if n else 0.0,
        "misses": misses,
    }


def main() -> int:
    """跑全部配置并打印/保存对比结果。"""
    documents = DocumentManager().load_destination_documents()
    splitter = AdvancedParentDocumentSplitter()
    parents, children = splitter.split_documents(documents)
    vectorstore = VectorStoreManager().load_vectorstore()

    hybrid = AdvancedHybridRetriever(
        vectorstore=vectorstore, documents=children, k=TOP_K * 3, use_cache=False
    )
    reranker = LLMReranker(top_k=TOP_K * 2)
    pipeline = AdvancedRAGPipeline(
        vectorstore=vectorstore,
        all_documents=children,
        parent_splitter=splitter,
        query_strategy="multi_query",
        top_k=TOP_K,
        enable_cache=False,
    )

    configs: dict[str, Callable[[str], list[Document]]] = {
        "dense": lambda q: vectorstore.similarity_search(q, k=TOP_K),
        "hybrid": lambda q: hybrid.retrieve(q)[:TOP_K],
        "hybrid+rerank": lambda q: reranker.rerank(q, hybrid.retrieve(q), top_k=TOP_K),
        "full": pipeline.retrieve,
    }

    print(
        f"语料：{len(documents)} 篇 / {sum(len(d.page_content) for d in documents)} 字；"
        f"切分：{len(parents)} 父块 / {len(children)} 子块；用例 {len(RAG_CASES)} 条；top_k={TOP_K}\n"
    )
    results = []
    for name, fn in configs.items():
        r = score_config(name, fn)
        results.append(r)
        print(
            f"  {name:14s} Recall@3={r['recall@3']:.3f}  MRR={r['mrr']:.3f}  "
            f"avg={r['avg_latency_s']:.2f}s  miss={r['misses']}"
        )

    report = {
        "corpus": {
            "documents": len(documents),
            "chars": sum(len(d.page_content) for d in documents),
            "parent_chunks": len(parents),
            "child_chunks": len(children),
            "vectorstore_count": vectorstore._collection.count(),
        },
        "top_k": TOP_K,
        "n_queries": len(RAG_CASES),
        "configs": results,
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已写入 {REPORT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
