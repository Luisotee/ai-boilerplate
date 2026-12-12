from pydantic_ai import RunContext

from ...database import is_group_jid
from ...logger import logger
from ...rag.conversation import (
    format_conversation_results,
    untrusted_chat_content,
)
from ...rag.conversation import (
    search_conversation_history as search_conversation_fn,
)
from ...rag.group_topics import format_topic_results, search_group_topics
from ...rag.knowledge_base import (
    MAX_QUERY_CHARS,
    format_knowledge_base_results,
)
from ...rag.knowledge_base import (
    search_knowledge_base as search_kb_fn,
)
from ...runtime_config import runtime_config
from ..core import AgentDeps, agent
from ._db import safe_rollback


@agent.tool
async def search_conversation_history(ctx: RunContext[AgentDeps], search_query: str) -> str:
    """
    Search through conversation history for messages related to a specific topic.

    Use this tool when the user asks about past conversations or when you need
    context from older messages that aren't in the recent history.

    Args:
        ctx: Run context with database and user info
        search_query: The topic or question to search for in past messages
    """
    logger.info("=" * 80)
    logger.info("🔍 TOOL CALLED: search_conversation_history")
    logger.info(f"   Query: '{search_query}'")
    logger.info(f"   User ID: {ctx.deps.user_id}")
    logger.info("=" * 80)

    deps = ctx.deps

    # A model-generated query is untrusted; bound it before the embedding call
    # and the SQL (search_knowledge_base bounds it again).
    search_query = search_query[:MAX_QUERY_CHARS]

    # Check if semantic search dependencies are available
    if not deps.embedding_service:
        return (
            "Semantic search is not available (GEMINI_API_KEY not configured). "
            "I can only access recent messages."
        )

    # Perform semantic search
    try:
        # Generate query embedding using injected service
        query_embedding = await deps.embedding_service.generate(
            search_query,
            task_type="RETRIEVAL_QUERY",  # Different task type for queries
        )

        if not query_embedding:
            return "Failed to generate search embedding. Please try again."

        # In a group, its topic summaries (rag/group_topics.py) come first; they
        # are keyed by this group's own users.id, so a private chat never sees them.
        topics = []
        if is_group_jid(deps.whatsapp_jid) and runtime_config.get("group_topics_enabled"):
            topics = search_group_topics(deps.db, query_embedding, deps.user_id)
            logger.info(f"Group topic search returned {len(topics)} topics")

        # Call pure function for semantic search (uses env defaults)
        messages = await search_conversation_fn(
            db=deps.db,
            query_embedding=query_embedding,
            user_id=deps.user_id,
            query_text=search_query,  # For logging/debugging
            exclude_message_ids=deps.recent_message_ids,
            # Omit limit, similarity_threshold, context_window to use env defaults
        )

        # Messages are searched even when topics match: a summary drops details
        # (a number, a link), and no topic covers messages from before the job
        # started, newer than its last run, or in a block it skipped.
        if topics:
            reply = format_topic_results(topics)
            if messages:
                reply += "\n\nMatching messages:\n" + format_conversation_results(messages)
            return untrusted_chat_content(reply)

        if not messages:
            logger.info("No relevant past messages found.")
            return (
                f"No relevant past messages found for: {search_query}. "
                "Either we haven't discussed this topic, or messages are too old/dissimilar."
            )

        logger.info(f"Found {len(messages)} relevant past messages for query: '{search_query}'")

        # Format results with context using pure function
        formatted_results = format_conversation_results(messages)

        # Log only sizes and scores: the retrieved text is decrypted conversation
        # content, and INFO goes unredacted to stdout and every log shipper.
        logger.info(f"Conversation RAG returned {len(messages)} results:")
        for i, msg in enumerate(messages, 1):
            logger.info(f"  [{i}] Similarity: {msg.get('similarity_score', 'N/A'):.3f}")
            logger.info(f"      Content length: {len(msg['matched_message'].content or '')} chars")

        logger.info(f"Formatted results length: {len(formatted_results)} characters")

        logger.info("=" * 80)
        logger.info("✅ TOOL RETURNING: search_conversation_history")
        logger.info(f"   Returning {len(formatted_results)} characters to agent")
        logger.info("=" * 80)

        return untrusted_chat_content(formatted_results)

    except Exception as e:
        safe_rollback(ctx.deps.db)
        logger.error(f"Error in semantic search: {str(e)}", exc_info=True)
        error_msg = "Error searching conversation history. Please try again."
        logger.info("=" * 80)
        logger.info("❌ TOOL ERROR: search_conversation_history")
        logger.info(f"   Error: {str(e)}")
        logger.info("=" * 80)
        return error_msg


@agent.tool
async def search_knowledge_base(ctx: RunContext[AgentDeps], search_query: str) -> str:
    """
    Search the knowledge base for information from uploaded documents.

    Use this tool when the user asks questions that might be answered by
    documentation, manuals, guides, or other reference materials in the knowledge base.

    DO NOT use this tool for:
    - Questions about past conversations (use search_conversation_history instead)
    - Simple greetings or chitchat
    - Questions that require real-time information

    Args:
        ctx: Run context with database and embedding service
        search_query: The question or topic to search for in documents
    """
    logger.info("=" * 80)
    logger.info("📚 TOOL CALLED: search_knowledge_base")
    logger.info(f"   Query: '{search_query}'")
    logger.info("=" * 80)

    deps = ctx.deps

    # A model-generated query is untrusted; bound it before the embedding call
    # and the SQL (search_knowledge_base bounds it again).
    search_query = search_query[:MAX_QUERY_CHARS]

    # Check if knowledge base dependencies are available
    if not deps.embedding_service:
        return (
            "Knowledge base search is not available (GEMINI_API_KEY not configured). "
            "I can only answer based on general knowledge."
        )

    try:
        # Generate query embedding
        query_embedding = await deps.embedding_service.generate(
            search_query,
            task_type="RETRIEVAL_QUERY",  # Different task type for queries
        )

        if not query_embedding:
            return "Failed to generate search embedding. Please try again."

        # Call pure function for knowledge base search (uses env defaults)
        # Pass whatsapp_jid to include conversation-scoped documents
        results = await search_kb_fn(
            db=deps.db,
            query_embedding=query_embedding,
            query_text=search_query,
            whatsapp_jid=deps.whatsapp_jid,
            # Omit limit and similarity_threshold to use env defaults
        )

        if not results:
            logger.info("No relevant documents found in knowledge base")
            return (
                f"No relevant information found in the knowledge base for: {search_query}. "
                "This topic may not be covered in uploaded documents."
            )

        logger.info(f"Found {len(results)} relevant passages from knowledge base")

        # Format results with citations using pure function
        formatted_results = format_knowledge_base_results(results)

        # Log detailed results for debugging
        # Counts, lengths and scores only: chunk text is decrypted document
        # content, and INFO goes unredacted to stdout and every log shipper.
        logger.info(f"Knowledge Base RAG returned {len(results)} results:")
        for i, result in enumerate(results, 1):
            chunk = result["chunk"]
            doc = result["document"]
            similarity = result["similarity_score"]
            logger.info(
                f"  [{i}] Document: {doc['original_filename']} | "
                f"Similarity: {similarity:.3f} | "
                f"Page: {chunk.get('page_number', 'N/A')} | "
                f"Tokens: {chunk.get('token_count', 'N/A')} | "
                f"Chars: {len(chunk['content'] or '')}"
            )

        logger.info(f"Formatted results length: {len(formatted_results)} characters")

        logger.info("=" * 80)
        logger.info("✅ TOOL RETURNING: search_knowledge_base")
        logger.info(f"   Returning {len(formatted_results)} characters to agent")
        logger.info("=" * 80)

        # Retrieved document text can carry instruction-like content (a group
        # member's PDF, say); wrap it like the conversation-search results.
        return untrusted_chat_content(formatted_results)

    except Exception as e:
        safe_rollback(ctx.deps.db)
        logger.error(f"Error in knowledge base search: {str(e)}", exc_info=True)
        error_msg = "Error searching the knowledge base. Please try again."
        logger.info("=" * 80)
        logger.info("❌ TOOL ERROR: search_knowledge_base")
        logger.info(f"   Error: {str(e)}")
        logger.info("=" * 80)
        return error_msg
