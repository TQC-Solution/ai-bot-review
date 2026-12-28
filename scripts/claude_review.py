#!/usr/bin/env python3
"""Review Pull Request bằng Claude API (Messages API) rồi đăng kết quả lên GitHub.

Gọi thẳng Claude API thay vì chạy Claude Code, vì Promotional credits của Console
dùng được cho Claude API nhưng không dùng được cho Claude Code.

Claude nhận diff của PR, đọc thêm file trong repo bằng các tool CHỈ ĐỌC bên dưới,
rồi gọi submit_review. Script (không phải Claude) là bên đăng comment.

Env (action.yml truyền vào): ANTHROPIC_API_KEY, ANTHROPIC_REVIEW_WORKSPACE_ID (tuỳ chọn),
CLAUDE_MODEL, PROMPT_FILE, GITHUB_TOKEN, GITHUB_REPOSITORY, GITHUB_WORKSPACE, PR_NUMBER.
"""
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import anthropic

MAX_TURNS = 40            # số vòng gọi model tối đa
WRAP_UP_TURNS = 5         # còn chừng này vòng thì nhắc Claude nộp kết quả
MAX_TOKENS = 64000
DIFF_BUDGET = 300_000     # ký tự diff gửi sẵn; phần còn lại Claude lấy bằng read_diff
TOOL_OUTPUT_LIMIT = 60_000
BODY_LIMIT = 60_000       # GitHub giới hạn 65536 ký tự mỗi comment

SKIP_FILES = re.compile(
    r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|bun\.lockb?|go\.sum|pubspec\.lock|"
    r"Podfile\.lock|Package\.resolved|composer\.lock|poetry\.lock|wire_gen\.go)$"
    r"|(^|/)(dist|build|node_modules)/|\.min\.(js|css)$|\.(g|freezed|mocks)\.dart$|\.map$")

TOOLS = [
    {
        "name": "read_file",
        "description": "Read a file of the repository (PR merged into its base branch). "
                       "Output lines are prefixed with their line number.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the repository root"},
                "start_line": {"type": "integer", "description": "First line, 1-based. Default 1"},
                "end_line": {"type": "integer", "description": "Last line. Default: end of file"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "search_code",
        "description": "Search the repository with an extended regular expression (grep -E). "
                       "Returns path:line:text.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "path": {"type": "string", "description": "Folder or file to search. Default: whole repository"},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "list_files",
        "description": "List the entries of one repository folder.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Folder. Default: repository root"}},
        },
    },
    {
        "name": "read_diff",
        "description": "Get the diff of one changed file, for files whose diff was not included up front.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "submit_review",
        "description": "Submit the finished review. Call exactly once, when the review is complete. "
                       "It is posted to the Pull Request as one review.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "Concise Markdown summary in the output format of the system prompt, "
                                   "or its exact 'no issues' sentence.",
                },
                "comments": {
                    "type": "array",
                    "description": "Inline comments, one finding each. Empty when there are no findings.",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "path": {"type": "string"},
                            "line": {"type": "integer",
                                     "description": "Line number in the NEW file, as printed in the diff"},
                            "body": {"type": "string"},
                        },
                        "required": ["path", "line", "body"],
                    },
                },
            },
            "required": ["summary", "comments"],
        },
    },
]


class ReviewError(Exception):
    """Lỗi đã biết, kèm hướng xử lý."""

    def __init__(self, title, detail="", fix="Xem log của bước này."):
        super().__init__(title)
        self.title, self.detail, self.fix = title, detail, fix


# ---------------------------------------------------------------- GitHub

class GitHub:
    def __init__(self, repo, token):
        self.base = f"{os.environ.get('GITHUB_API_URL', 'https://api.github.com')}/repos/{repo}"
        self.token = token

    def request(self, method, path, payload=None):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json", "User-Agent": "ai-code-reviewer"})
        with urllib.request.urlopen(req, timeout=60) as res:
            return json.load(res)

    def pull(self, number):
        return self.request("GET", f"/pulls/{number}")

    def files(self, number):
        result, page = [], 1
        while True:
            batch = self.request("GET", f"/pulls/{number}/files?per_page=100&page={page}")
            result += batch
            if len(batch) < 100:
                return result
            page += 1

    def post_review(self, number, sha, body, comments):
        return self.request("POST", f"/pulls/{number}/reviews",
                            {"commit_id": sha, "event": "COMMENT", "body": body, "comments": comments})


# ---------------------------------------------------------------- Diff

def annotate_patch(patch):
    """Thêm số dòng file MỚI vào patch. Trả về (text, tập số dòng comment được)."""
    out, lines, new = [], set(), 0
    for row in patch.split("\n"):
        header = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", row)
        if header:
            new = int(header.group(1))
            out.append(row)
        elif row.startswith(("+", " ")):
            out.append(f"{row[0]}{new:>5} | {row[1:]}")
            lines.add(new)
            new += 1
        elif row.startswith("-"):
            out.append(f"-      | {row[1:]}")
        else:  # "\ No newline at end of file"
            out.append(row)
    return "\n".join(out), lines


def prepare_diff(files):
    """Trả về (diff theo path, số dòng comment được theo path, nội dung gửi cho Claude)."""
    diffs, lines, included, notes, used = {}, {}, [], [], 0
    for f in files:
        path, head = f["filename"], f"{f['status']}, +{f['additions']} -{f['deletions']}"
        if f.get("previous_filename"):
            head += f", renamed from {f['previous_filename']}"
        if SKIP_FILES.search(path):
            notes.append(f"- {path} ({head}): generated or lock file, not reviewed")
            continue
        if not f.get("patch"):
            notes.append(f"- {path} ({head}): GitHub returned no diff (binary, rename only or too large); "
                         "use read_file if it matters")
            continue
        text, lines[path] = annotate_patch(f["patch"])
        diffs[path] = f"### {path} ({head})\n{text}"
        if used + len(diffs[path]) > DIFF_BUDGET:
            notes.append(f"- {path} ({head}): diff not included here, call read_diff to review it")
            continue
        used += len(diffs[path])
        included.append(diffs[path])
    content = "\n\n".join(included)
    if notes:
        content += "\n\n### Changed files without a diff above\n" + "\n".join(notes)
    return diffs, lines, content


# ---------------------------------------------------------------- Tools

def limit(text):
    if len(text) <= TOOL_OUTPUT_LIMIT:
        return text
    return text[:TOOL_OUTPUT_LIMIT] + "\n[truncated: narrow the request to see the rest]"


class Tools:
    """Tool chỉ đọc, giới hạn trong thư mục repo. Code trong PR là dữ liệu không tin cậy."""

    def __init__(self, root, diffs):
        self.root, self.diffs = Path(root).resolve(), diffs

    def resolve(self, path):
        target = (self.root / (path or ".")).resolve()  # resolve() đi theo cả symlink
        if target != self.root and self.root not in target.parents:
            raise ValueError("path is outside the repository")
        # .git/config chứa GITHUB_TOKEN do actions/checkout lưu lại
        if ".git" in target.relative_to(self.root).parts:
            raise ValueError(".git is not readable")
        return target

    def read_file(self, path, start_line=1, end_line=None):
        rows = self.resolve(path).read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(int(start_line), 1)
        picked = rows[start - 1:int(end_line) if end_line else None]
        return limit("\n".join(f"{i:>5} | {r}" for i, r in enumerate(picked, start))) or "(no lines in this range)"

    def search_code(self, pattern, path="."):
        target = self.resolve(path).relative_to(self.root)
        res = subprocess.run(
            ["grep", "-rnIE", "--exclude-dir=.git", "--exclude-dir=node_modules",
             "-e", pattern, "--", f"./{target}"],
            cwd=self.root, capture_output=True, text=True, errors="replace", timeout=30)
        if res.returncode > 1:
            raise ValueError(res.stderr.strip()[:500] or "grep failed")
        return limit("\n".join(r[:400] for r in res.stdout.splitlines())) or "(no match)"

    def list_files(self, path="."):
        entries = sorted(self.resolve(path).iterdir())
        return limit("\n".join(e.name + ("/" if e.is_dir() else "") for e in entries if e.name != ".git")) or "(empty)"

    def read_diff(self, path):
        if path not in self.diffs:
            raise ValueError("no diff for this path")
        return limit(self.diffs[path])

    def run(self, block):
        """Chạy một tool_use, luôn trả về tool_result (lỗi thì is_error)."""
        result = {"type": "tool_result", "tool_use_id": block.id}
        try:
            if block.name not in ("read_file", "search_code", "list_files", "read_diff"):
                raise ValueError(f"unknown tool {block.name}")
            result["content"] = getattr(self, block.name)(**block.input)
        except (ValueError, TypeError, OSError, subprocess.TimeoutExpired) as e:
            result.update(content=f"Error: {e}", is_error=True)
        return result


# ---------------------------------------------------------------- Claude

def parse_review(data):
    """Kiểm tra input của submit_review trước khi đăng lên PR."""
    summary, comments = data.get("summary"), data.get("comments")
    if not isinstance(summary, str) or not summary.strip() or not isinstance(comments, list):
        raise ValueError("summary must be non-empty text and comments must be a list")
    for c in comments:
        if not (isinstance(c, dict) and isinstance(c.get("path"), str)
                and type(c.get("line")) is int and isinstance(c.get("body"), str)):
            raise ValueError("each comment needs path, line (integer) and body")
    return summary.strip(), comments


def run_review(client, model, system, content, tools):
    """Vòng lặp tool use. Trả về (summary, comments)."""
    # Lịch sử chỉ được nối thêm, không sửa: thinking block gắn với hội thoại sinh ra nó.
    messages = [{"role": "user", "content": content}]
    nudged = False
    for turn in range(1, MAX_TURNS + 1):
        with client.beta.messages.stream(
            model=model,
            max_tokens=MAX_TOKENS,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            cache_control={"type": "ephemeral"},
            tools=TOOLS,
            messages=messages,
            # Bộ lọc an toàn có thể từ chối nhầm code bảo mật; API tự chạy lại bằng model dự phòng.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        ) as stream:
            response = stream.get_final_message()

        u = response.usage
        calls = [b for b in response.content if b.type == "tool_use"]
        print(f"[{turn}] {response.model} stop={response.stop_reason} in={u.input_tokens} "
              f"cache_read={u.cache_read_input_tokens} cache_write={u.cache_creation_input_tokens} "
              f"out={u.output_tokens} tools={[b.name for b in calls]}", flush=True)
        messages.append({"role": "assistant", "content": response.content})

        if response.stop_reason == "tool_use":
            results = []
            for block in calls:
                if block.name == "submit_review":
                    try:
                        return parse_review(block.input)
                    except ValueError as e:
                        results.append({"type": "tool_result", "tool_use_id": block.id,
                                        "content": f"Error: {e}", "is_error": True})
                else:
                    results.append(tools.run(block))
            if MAX_TURNS - turn <= WRAP_UP_TURNS:
                results.append({"type": "text", "text": "Almost out of turns: call submit_review now "
                                                        "with the findings you have verified."})
            messages.append({"role": "user", "content": results})
        elif response.stop_reason == "end_turn" and not nudged:
            nudged = True
            messages.append({"role": "user", "content": "Submit the review by calling submit_review."})
        else:
            raise ReviewError("Claude dừng trước khi nộp review", f"stop_reason={response.stop_reason}",
                              "Re-run job; nếu lặp lại, tách nhỏ PR.")
    raise ReviewError("Review chưa xong sau số vòng tối đa", f"{MAX_TURNS} vòng",
                      "Tách nhỏ PR hoặc tăng MAX_TURNS trong scripts/claude_review.py.")


def explain_api_error(e):
    """Đổi lỗi của SDK thành ReviewError có hướng xử lý. Luôn kèm nguyên văn lỗi của API."""
    console = "https://platform.claude.com"
    if isinstance(e, anthropic.AuthenticationError):
        return ReviewError("Anthropic API key không hợp lệ hoặc đã bị thu hồi", e.message,
                           "Cập nhật secret truyền vào openrouter-api-key.")
    if isinstance(e, anthropic.PermissionDeniedError):
        return ReviewError("API key không có quyền", e.message, f"Kiểm tra quyền của key/workspace tại {console}.")
    if isinstance(e, anthropic.NotFoundError):
        return ReviewError("Không tìm thấy model hoặc workspace", e.message,
                           "Kiểm tra input model và anthropic-workspace-id.")
    if isinstance(e, anthropic.RateLimitError):
        return ReviewError("Bị rate limit hoặc chạm giới hạn chi tiêu", e.message,
                           f"Chờ vài phút rồi re-run; nếu lặp lại, xem Limits tại {console}.")
    if isinstance(e, anthropic.APIStatusError):
        if e.status_code >= 500:
            return ReviewError("Claude API quá tải hoặc gặp sự cố", e.message,
                               "Chờ vài phút rồi re-run; xem https://status.claude.com.")
        return ReviewError(f"Claude API từ chối request ({e.status_code})", e.message,
                           f"Nếu báo thiếu credit: xem {console}/spending/billing. "
                           "Nếu báo thiếu workspace: điền anthropic-workspace-id (wrkspc_...).")
    return ReviewError("Không kết nối được Claude API", str(e), "Kiểm tra mạng của runner rồi re-run.")


# ---------------------------------------------------------------- Đăng review

def cut(text):
    return text if len(text) <= BODY_LIMIT else text[:BODY_LIMIT] + "\n\n…(đã cắt bớt)"


def with_extra(summary, extra):
    if not extra:
        return cut(summary)
    items = "\n\n".join(f"**`{c['path']}:{c['line']}`**\n\n{c['body']}" for c in extra)
    return cut(f"{summary}\n\n---\n\n{items}")


def publish(gh, number, sha, summary, comments, lines):
    # GitHub từ chối cả review nếu một comment nằm ngoài diff, nên đưa các mục đó vào phần tổng kết
    inline = [c for c in comments if c["line"] in lines.get(c["path"], ())]
    extra = [c for c in comments if c not in inline]
    payload = [{"path": c["path"], "line": c["line"], "side": "RIGHT", "body": cut(c["body"])} for c in inline]
    try:
        review = gh.post_review(number, sha, with_extra(summary, extra), payload)
    except urllib.error.HTTPError as e:
        if e.code != 422 or not payload:
            raise
        print("::warning::GitHub từ chối inline comment, gộp tất cả vào phần tổng kết")
        review = gh.post_review(number, sha, with_extra(summary, comments), [])
        inline = []
    print(f"Đã đăng review ({len(inline)} inline / {len(comments)} mục): {review.get('html_url')}")


def main():
    env = os.environ
    for name in ("ANTHROPIC_API_KEY", "GITHUB_TOKEN", "PR_NUMBER"):
        if not env.get(name, "").strip():
            raise ReviewError(f"Thiếu {name}", "", "Kiểm tra secret; action chỉ chạy với sự kiện pull_request "
                                                    "(PR từ fork không nhận được secret).")
    number = int(env["PR_NUMBER"])
    gh = GitHub(env["GITHUB_REPOSITORY"], env["GITHUB_TOKEN"])
    pull = gh.pull(number)
    diffs, lines, diff_text = prepare_diff(gh.files(number))
    if not diffs:
        print("PR không có thay đổi cần review.")
        return

    workspace = env.get("ANTHROPIC_REVIEW_WORKSPACE_ID", "").strip()
    client = anthropic.Anthropic(
        api_key=env["ANTHROPIC_API_KEY"].strip(),
        default_headers={"anthropic-workspace-id": workspace} if workspace else None)
    content = (f"Pull Request #{number}: {pull['title']}\n\n"
               f"<pr_description>\n{(pull.get('body') or '')[:10000]}\n</pr_description>\n\n"
               f"<diff>\n{diff_text}\n</diff>")
    system = Path(env["PROMPT_FILE"]).read_text(encoding="utf-8")
    try:
        summary, comments = run_review(client, env["CLAUDE_MODEL"], system, content,
                                       Tools(env["GITHUB_WORKSPACE"], diffs))
    except anthropic.APIError as e:
        raise explain_api_error(e) from e
    publish(gh, number, pull["head"]["sha"], summary, comments, lines)


def fail(err):
    detail = re.sub(r"sk-ant-[\w-]+|gh[a-z]_\w+|github_pat_\w+", "***", " ".join(str(err.detail).split()))[:500]
    message = f"{err.title}. Chi tiết: {detail or 'không có'}. Cách xử lý: {err.fix}"
    print("::error title=AI Review::" + message.replace("%", "%25"))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(f"\n## ❌ AI Review: {err.title}\n\n- **Chi tiết:** {detail or 'không có'}\n"
                    f"- **Cách xử lý:** {err.fix}\n")
    sys.exit(1)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except ReviewError as e:
        fail(e)
    except urllib.error.HTTPError as e:
        fail(ReviewError(f"GitHub API lỗi {e.code}", e.read().decode(errors="replace"),
                         "Kiểm tra github-token và quyền pull-requests: write trong workflow."))
    except urllib.error.URLError as e:
        fail(ReviewError("Không kết nối được GitHub API", e.reason, "Kiểm tra mạng của runner rồi re-run."))
