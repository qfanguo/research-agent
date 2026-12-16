import asyncio
import os
import json
import re
try:
    from google import genai
except ImportError:
    try:
        import google.genai as genai
    except ImportError:
        raise ImportError("Could not find 'google-genai' package. Please run: pip install google-genai")
from typing import Dict, Any, List
from . import config

# Models tried in order. A model that fails hard (quota exhausted, not found,
# billing, overloaded after retries) is skipped for the rest of the run.
# Override with GEMINI_MODELS="model-a,model-b".
DEFAULT_MODELS = ["gemini-3-flash-preview", "gemini-3.6-flash", "gemini-3.1-flash-lite"]
BATCH_SIZE = 12  # free tier allows ~20 requests/day/model


class Processor:
    def __init__(self):
        api_key = os.environ.get("GEMINI_API_KEY")
        if not api_key:
            raise ValueError("GEMINI_API_KEY environment variable not set")
        # Preview models (e.g. gemini-3-flash-preview) are only served on v1beta.
        self.client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        env_models = os.environ.get("GEMINI_MODELS", "").strip()
        self.models = [m.strip() for m in env_models.split(",") if m.strip()] or list(DEFAULT_MODELS)
        self.dead_models = set()
        # Free tier has low per-minute limits: keep concurrency small.
        self.sem = asyncio.Semaphore(1)
        self.max_retries = 3

    @property
    def model_name(self):
        for m in self.models:
            if m not in self.dead_models:
                return m
        return self.models[-1]

    async def _generate(self, prompt: str, json_mode: bool = False):
        """Calls Gemini, retrying transient errors and falling back to the next model."""
        cfg = {"response_mime_type": "application/json"} if json_mode else None
        last_err = None
        for model in self.models:
            if model in self.dead_models:
                continue
            for attempt in range(self.max_retries):
                try:
                    kwargs = {"model": model, "contents": prompt}
                    if cfg:
                        kwargs["config"] = cfg
                    response = await asyncio.wait_for(
                        self.client.aio.models.generate_content(**kwargs), timeout=180
                    )
                    if not (response.text or "").strip():
                        raise ValueError("empty response")
                    return response
                except Exception as e:
                    last_err = e
                    code = getattr(e, "code", None)
                    msg = str(e)
                    hard = code in (400, 401, 402, 403, 404) or (
                        code == 429 and ("PerDay" in msg or "per day" in msg.lower())
                    )
                    if hard:
                        break
                    if attempt < self.max_retries - 1:
                        wait = 20 * (attempt + 1) if code in (429, 503) else 2 ** attempt
                        await asyncio.sleep(wait)
            print(f"[Processor] Model {model} unavailable, falling back: {repr(last_err)[:200]}")
            self.dead_models.add(model)
        raise last_err or RuntimeError("no models available")

    def _repair_json(self, text: str) -> str:
        """
        Fixes common AI JSON errors: trailing commas and improper LaTeX escapes.
        """
        text = text.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
        # 1. Remove trailing commas before closing braces/brackets
        text = re.sub(r',\s*([\]}])', r'\1', text)
        # 2. Fix improper backslashes (common in ArXiv LaTeX math)
        text = re.sub(r'(?<!\\)\\(?!["\\/bfnrtu])', r'\\\\', text)
        return text

    @staticmethod
    def _categorize(item: Dict[str, Any]) -> None:
        is_repo = "github.com" in item.get('link', '').lower()
        if is_repo:
            item['type'] = 'repo'
            item['display_category'] = "Top Repo"
        elif item.get('type') == 'paper':
            item['display_category'] = "Top Paper"
        elif item.get('type') == 'video':
            item['display_category'] = "Top Video"
        else:
            item['display_category'] = "Top News"

    @staticmethod
    def _error_result(err) -> Dict[str, Any]:
        return {
            "summary": f"Error processing content: {repr(err)}",
            "relevance_score": 0,
            "one_sentence_takeaway": "Error.",
            "tags": [],
            "_error": True,
        }

    def _build_prompt(self, batch: List[Dict[str, Any]]) -> str:
        blocks = []
        for idx, item in enumerate(batch):
            # Strip backslashes so the model doesn't mimic LaTeX escapes.
            content = (item.get('summary', '') or '').replace("\\", " ")[:4000]
            blocks.append(
                f"### Item {idx}\nTitle: {item.get('title')}\nSource: {item.get('source')}\nContent: {content}"
            )
        items_text = "\n\n".join(blocks)
        return f"""
        You are a research assistant for a Senior ML Engineer.
        Analyze EACH of the {len(batch)} articles/papers below independently and extract key information.
        Interests: {", ".join(config.USER_INTERESTS)}.

        {items_text}

        Return a JSON object: {{"items": [ ... ]}} with exactly one entry per item above, each containing:
        - id: Integer, the item number shown in "### Item N".
        - summary: A structured technical summary consisting of 3-4 bulleted points (using \n before each point). Focus on architecture and impact. Use **bold** for key terms.
        - key_results: List of 5 concise bullet points.
        - relevance_score: Integer 1-10.
        - signal_type: One of ["Release", "Engineering Blog", "Framework Update", "Paper", "General News"].
          - "Release": Foundation Model releases (e.g. GLM-5, Qwen-Image), Major Product Launches, Business Updates from Major Labs (e.g. OpenAI testing ads).
          - "Engineering Blog": Tool Updates (e.g. Cursor, ElevenLabs), Deep Technical "How we built it", Industry Tweets (if applicable).
          - "Framework Update": Major library release (LangChain, LlamaIndex, HF).
          - "Paper": ArXiv papers AND Deep Research Blogs (e.g. DeepMind DeepThink, Google Research).
          - "General News": General commentary, opinion pieces, low-technical news.
        - one_sentence_takeaway: A snappy, subject-action-result takeaway (MAX 20 words).
          CRITICAL: Start with the organization, university, or lead author (e.g., "DeepMind introduces...", "Stanford Research shows...", "OpenAI launches...").
        - lead_institution: String. If this is a paper, extract the primary university or lab name. Otherwise use the source name.
        - tags: List of 5 keywords.

        CRITICAL OUTPUT RULES:
        1. DO NOT use LaTeX math symbols.
        2. one_sentence_takeaway MUST start with an Entity/Institution name.
        3. summary MUST be formatted with clear line breaks (\n) and bullets.
        4. Output strictly valid, parsable JSON.
        5. PENALIZE PROMOTIONAL CONTENT: If the content is an event announcement, webinar, sales pitch, or a simple "join us" call to action, set relevance_score to 1-3. We want technical depth, not ads.
        """

    async def _process_chunk(self, batch: List[Dict[str, Any]], depth: int = 0) -> None:
        try:
            async with self.sem:
                response = await self._generate(self._build_prompt(batch), json_mode=True)
            parsed = json.loads(self._repair_json(response.text), strict=False)
            entries = parsed.get("items", []) if isinstance(parsed, dict) else parsed
            by_id = {}
            for pos, entry in enumerate(entries if isinstance(entries, list) else []):
                if isinstance(entry, dict):
                    try:
                        key = int(entry.get("id", pos))
                    except (TypeError, ValueError):
                        key = pos
                    by_id[key] = entry
            for idx, item in enumerate(batch):
                result = by_id.get(idx)
                item['processed'] = result if result else self._error_result("missing from model output")
        except Exception as e:
            all_dead = all(m in self.dead_models for m in self.models)
            if depth == 0 and len(batch) > 3 and not all_dead:
                # Malformed output on a big batch: retry once as two smaller batches.
                print(f"Batch of {len(batch)} failed ({repr(e)[:120]}), retrying as two halves")
                half = len(batch) // 2
                await self._process_chunk(batch[:half], depth + 1)
                await self._process_chunk(batch[half:], depth + 1)
                return
            print(f"Error processing batch of {len(batch)} (first: {batch[0].get('title')}): {repr(e)[:300]}")
            for item in batch:
                item['processed'] = self._error_result(e)

    async def process_batch(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Processes items in chunks of BATCH_SIZE per model call."""
        for item in items:
            self._categorize(item)
        chunks = [items[i:i + BATCH_SIZE] for i in range(0, len(items), BATCH_SIZE)]
        print(f"[Processor] {len(items)} items in {len(chunks)} calls, models: {self.models}")
        await asyncio.gather(*(self._process_chunk(c) for c in chunks))
        failed = sum(1 for i in items if i.get('processed', {}).get('_error'))
        print(f"[Processor] Done: {len(items) - failed} ok, {failed} failed. Active model: {self.model_name}")
        return items

    async def generate_global_summary(self, items: List[Dict[str, Any]]) -> str:
        """Synthesizes a master summary from the top items (Async)."""
        if not items:
            return ""
        
        context_items = []
        for i in items[:8]:
            title = i.get('title', 'Untitled')
            takeaway = i.get('processed', {}).get('one_sentence_takeaway', 'No takeaway available')
            if title == 'Untitled':
                 print(f"Warning: Item missing title found in global summary generation: {i}")
            context_items.append(f"- {title}: {takeaway}")

        context = "\n".join(context_items)
        
        prompt = f"""
        You are a lead researcher summarizing today's key breakthroughs in AI (RAG, Agents, Vibe Coding).
        Write a single, authoritative, and snappy executive summary (The Signal) (3-4 sentences).

        Context:
        {context}
        """

        try:
            response = await self._generate(prompt)
            return response.text.strip()
        except Exception as e:
            print(f"Error generating global summary: {e}")
            return "Breaking updates in RAG and Agentic systems continue to push the boundaries of LLM capabilities."

    async def generate_trending_topics(self, items: List[Dict[str, Any]]) -> dict:
        """Identifies trending themes and writes a personalized Saturday plan (Async)."""
        if not items:
            return {"plan_html": "<p>Relax and recharge! No major trends this week.</p>"}

        context_items = []
        for i in items[:20]:
            title = i.get('title', 'Untitled')
            summary = i.get('processed', {}).get('summary', 'No summary available')
            link = i.get('link', '#')
            if title == 'Untitled':
                 print(f"Warning: Item missing title found in trending topics generation: {i}")    
            context_items.append(f"- {title} ({link}): {summary}")
        
        context = "\n".join(context_items)
        interests_str = ", ".join(config.USER_INTERESTS)

        prompt = f"""
        You are an elite productivity & learning coach for a Senior ML Engineer.
        User Interests: {interests_str}

        Based on this week's top research below, create a "Personalized Saturday Learning Plan" designed for 1 hour of deep reading and exploration.
        
        Context:
        {context}

        Output strictly a JSON object with a single key "plan_html".
        The value should be an HTML string (NO markdown, NO ```html``` blocks) representing the plan.
        
        HTML Format Requirements:
        - Use clean, semantic HTML.
        - Structure:
            <div class="saturday-plan">
                <p class="plan-intro">Here is your high-leverage learning plan for the weekend, curated for {interests_str}. This plan is designed for approximately 1 hour of dedicated focus.</p>
                
                <div class="deep-dive-section">
                    <h3>Weekly Trending Deep Dive</h3>
                    <div class="deep-dive-content">
                        [Provide a detailed synthesis of the major trending topic of the week. Explain why it matters, the architectural shifts it represents, and how it relates to {interests_str}. Use bullet points for key takeaways. IMPORTANT: Include clickable links using <a href="...">text</a> to the relevant papers/repos/blogs from the context provided above.]
                    </div>
                </div>

                <div class="plan-item">
                    <span class="plan-time">Morning: Deep Technical Study (30 mins)</span>
                    <div class="plan-content">
                        <strong>Topic:</strong> [Specific paper/repo/blog to study based on trends].<br>
                        <strong>Why:</strong> [Reasoning for this choice].<br>
                        <strong>Action:</strong> Review the <a href="[LINK]">original source</a> and focus on [specific technical aspect like architecture, evaluation, or implementation].
                    </div>
                </div>

                <div class="plan-item">
                    <span class="plan-time">Afternoon: Practical Experimentation (20 mins)</span>
                    <div class="plan-content">
                        <strong>Activity:</strong> [suggest a small experiment, code snippet to try, or tool to test related to the morning topic].<br>
                        <strong>Resource:</strong> Check out the <a href="[LINK]">project repository/resource</a> to get started.
                    </div>
                </div>

                <div class="plan-item">
                    <span class="plan-time">Evening: Strategic Reflection (10 mins)</span>
                    <div class="plan-content">
                        [A thought-provoking question or perspective to consider regarding the long-term impact of this week's trends].
                    </div>
                </div>
            </div>

        CRITICAL: 
        1. You MUST include clickable links (using <a href="...">) to the original sources (papers, repos, blogs) where specified. Use the links provided in the context.
        2. In the Deep Dive section, reference specific items from the context and include their links inline (e.g., "OpenAI's <a href="https://...">GPT-5.2</a> demonstrates...").
        3. Ensure the content is substantial enough for a 1-hour session.
        4. The "Weekly Trending Deep Dive" should be a multi-paragraph synthesis of the most significant trend.
        """

        try:
            response = await self._generate(prompt, json_mode=True)
            return json.loads(self._repair_json(response.text), strict=False)
        except Exception as e:
            print(f"Error generating Saturday plan: {e}")
            return {"plan_html": "<p>Could not generate plan due to an error.</p>"}
