#!/usr/bin/env python3
"""In lý do thật khi bước "Run Claude Code Review" fail.

claude-code-action ẩn nội dung lỗi, chỉ báo "subtype success with is_error:true".
Lý do thật (hết credit, API key sai, API quá tải...) nằm trong execution file.
Script chỉ in thông báo lỗi, KHÔNG in hội thoại vì có thể chứa code/secret.
Luôn thoát mã 0: job đã fail sẵn, bước này chỉ để giải thích.
"""
import json
import os
import re
import sys

MAX_LEN = 500

# (HTTP status, mã lỗi SDK, mẫu trong text, tiêu đề, hướng xử lý) - xét theo thứ tự
CAUSES = [
    ({401, 403}, {"authentication_failed", "oauth_org_not_allowed"},
     r"invalid (bearer token|api key|authentication)|authentication|oauth token|/login|not logged in",
     "Anthropic API key không hợp lệ hoặc đã bị thu hồi",
     "Kiểm tra key (sk-ant-api...) tại https://platform.claude.com, cập nhật secret truyền vào openrouter-api-key rồi re-run."),
    ({402}, {"billing_error"}, r"credit balance|billing",
     "Lỗi thanh toán/credit của tài khoản Anthropic API",
     "Nạp credit hoặc kiểm tra Billing của organization gắn với API key tại https://platform.claude.com."),
    ({429}, {"rate_limit"}, r"hit your .*limit|limit reached|usage limit|rate.?limit",
     "Anthropic API bị rate limit hoặc chạm giới hạn sử dụng",
     "Chờ vài phút rồi bấm Re-run failed jobs; nếu lặp lại, kiểm tra Limits tại https://platform.claude.com."),
    ({500, 502, 503, 504, 529}, {"server_error", "overloaded"}, r"overloaded|internal server error",
     "API Claude quá tải hoặc gặp sự cố",
     "Chờ vài phút rồi re-run; xem https://status.claude.com."),
    ({413}, set(), r"prompt is too long|request too large",
     "Prompt quá dài", "PR hoặc bộ rules quá lớn; tách nhỏ PR."),
]


def clean(text):
    """Che token, gộp về một dòng và cắt ngắn."""
    text = re.sub(r"sk-ant-[\w-]+|gh[a-z]_\w+|github_pat_\w+", "***", str(text))
    text = " ".join(text.split())
    return text[:MAX_LEN] + ("…" if len(text) > MAX_LEN else "")


def load_messages():
    path = os.environ.get("EXECUTION_FILE") or os.path.join(
        os.environ.get("RUNNER_TEMP", ""), "claude-execution-output.json")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [m for m in data if isinstance(m, dict)]


def diagnose(messages):
    """Trả về (tiêu đề, chi tiết, hướng xử lý)."""
    result = next((m for m in reversed(messages) if m.get("type") == "result"), None)
    if result is None:
        return ("Claude dừng trước khi trả kết quả", "",
                "Xem log bước Run Claude Code Review.")

    subtype = result.get("subtype")
    if subtype == "success" and not result.get("is_error"):
        return ("Claude đã chạy xong, lỗi nằm ở claude-code-action",
                f"num_turns={result.get('num_turns')}",
                "Xem dòng lỗi của bước Run Claude Code Review (ví dụ vượt --max-turns).")
    if subtype == "error_max_turns":
        return ("Review chạm giới hạn --max-turns", f"num_turns={result.get('num_turns')}",
                "Tăng --max-turns trong action.yml hoặc tách nhỏ PR.")

    detail = clean(result.get("result") or "; ".join(map(str, result.get("errors") or [])))
    codes = {m["error"] for m in messages
             if m.get("type") == "assistant" and isinstance(m.get("error"), str)}
    status = result.get("api_error_status")
    if status is None:
        found = re.search(r"API Error:\s*(\d{3})\b", detail)
        status = int(found.group(1)) if found else None

    # Ưu tiên mã HTTP, rồi mã lỗi SDK, cuối cùng mới đoán theo nội dung
    for match in (lambda c: status in c[0],
                  lambda c: bool(codes & c[1]),
                  lambda c: re.search(c[2], detail, re.I)):
        for cause in CAUSES:
            if match(cause):
                return cause[3], detail, cause[4]
    return ("Claude báo lỗi chưa phân loại", detail or f"subtype={subtype}",
            "Xem chi tiết lỗi ở trên.")


def main():
    try:
        title, detail, fix = diagnose(load_messages())
    except Exception as e:  # không để bước giải thích gây thêm lỗi
        title, detail, fix = ("Không đọc được file kết quả của Claude", type(e).__name__,
                              "Xem log bước Run Claude Code Review.")

    message = f"{title}. Chi tiết: {detail or 'không có'}. Cách xử lý: {fix}"
    print("::error title=AI Review::" + message.replace("%", "%25"))

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        safe = detail.replace("`", "'") or "không có"
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"\n## ❌ AI Review: {title}\n\n- **Chi tiết:** `{safe}`\n- **Cách xử lý:** {fix}\n")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
