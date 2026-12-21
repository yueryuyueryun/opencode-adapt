"""题面模板：opencode 拿到的输入（单条 user message）。"""

PROMPT_VERSION = "v10-raw-pred"

INSTRUCTIONS = """You are answering a research question that needs evidence from the web.

Rules:
1. Break the question into the facts/constraints that must all hold.
2. For each constraint, use the `search` tool to find candidate pages, then `visit`
   the 2-5 most promising ones to collect evidence (quotes, numbers, names, dates).
3. You have a limited tool budget: at most {max_tool_calls} tool calls in total
   (`search` and `visit` combined). Prefer precise queries over many vague ones.
4. When the evidence pins down the answer, stop searching and answer.
5. Your ENTIRE reply must be the answer itself and nothing else. Do NOT show your
   reasoning or thinking process. No explanation, no analysis, no markdown, no
   quotes, no "Answer:" prefix, no closing remarks.
   Reply with one short line (a name, a number, a date, a phrase or a code).
   If you cannot determine it, reply with exactly: UNKNOWN

Question:
{question}
"""


def build_prompt(question, language=None, max_tool_calls=40):
    q = (question or "").strip()
    lang = (language or "").lower()
    if lang.startswith("zh"):
        head = "（题目为中文，请用中文作答，答案只输出最后一行。）\n\n"
    else:
        head = ""
    return head + INSTRUCTIONS.format(question=q, max_tool_calls=max_tool_calls)
